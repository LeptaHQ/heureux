"""Bounded, on-demand consumers of the two persistent simulation queues."""

import logging
import threading
import time
from contextlib import nullcontext

from django.db import DatabaseError, InterfaceError, OperationalError, close_old_connections, connections
from django.utils import timezone

from . import copilot_runtime

logger = logging.getLogger(__name__)


def save_result(save, *args):
    # The provider has already answered. Retry only the claim-checked transaction,
    # including when the database committed but its acknowledgement was lost.
    for delay in (0.25, 1):
        try:
            return save(*args)
        except (InterfaceError, OperationalError) as exc:
            logger.warning("Retrying evaluation save error=%s", type(exc).__name__)
            connections.close_all()
            time.sleep(delay)
    return save(*args)


class JobQueue:
    """One HTTP consumer and one Copilot consumer, with no per-request backlog in RAM."""

    def __init__(self, name, claim, run, expire):
        self.name = name
        self.claim = claim
        self.run = run
        self.expire = expire
        self._lock = threading.Lock()
        self._changed = {False: threading.Event(), True: threading.Event()}
        self._threads = {}
        self._current = {}
        self._stopping = False

    def wake(self, provider=None):
        lanes = self._changed if provider is None else (provider in copilot_runtime.MODELS,)
        with self._lock:
            if self._stopping:
                return
            for copilot in lanes:
                self._changed[copilot].set()
                if copilot not in self._threads:
                    self._start(copilot)

    def _start(self, copilot):
        thread = threading.Thread(
            target=self._drain, args=(copilot,), daemon=True,
            name=f"{self.name}-evaluation-{'copilot' if copilot else 'http'}",
        )
        try:
            thread.start()
        except (OSError, RuntimeError) as exc:
            # Leave the durable job unclaimed for the next poll or worker startup.
            logger.error("%s evaluation worker could not start error=%s", self.name, type(exc).__name__)
            return
        self._threads[copilot] = thread

    def stop(self):
        with self._lock:
            self._stopping = True
            for changed in self._changed.values():
                changed.set()
            jobs = list(self._current.values())
        for job in jobs:
            close_old_connections()
            try:
                self.expire(job)
            except (DatabaseError, InterfaceError) as exc:
                logger.warning("%s evaluation release failed error=%s", self.name, type(exc).__name__)
            finally:
                connections.close_all()

    def _drain(self, copilot):
        changed = self._changed[copilot]
        failures = 0
        try:
            while True:
                changed.clear()
                if self._stopping:
                    return
                try:
                    # Wait without a database connection, lease, credentials or provider deadline.
                    with copilot_runtime.runtime_slot() if copilot else nullcontext():
                        if self._stopping:
                            return
                        job, next_lease = self.claim(copilot=copilot)
                        if job is not None:
                            with self._lock:
                                self._current[copilot] = job
                            try:
                                if self._stopping:
                                    self.expire(job)
                                    return
                                self.run(job)
                            finally:
                                with self._lock:
                                    del self._current[copilot]
                    failures = 0
                except (DatabaseError, InterfaceError, OSError) as exc:
                    failures += 1
                    logger.warning("%s evaluation queue interrupted error=%s", self.name, type(exc).__name__)
                    if failures >= 3:
                        return
                finally:
                    connections.close_all()
                if failures:
                    changed.wait(failures)
                    continue
                if job is None:
                    if next_lease is None:
                        return
                    changed.wait(max(0, (next_lease - timezone.now()).total_seconds()))
        finally:
            with self._lock:
                del self._threads[copilot]
                # A commit can land between the last empty query and this handoff.
                if changed.is_set() and not self._stopping:
                    self._start(copilot)
