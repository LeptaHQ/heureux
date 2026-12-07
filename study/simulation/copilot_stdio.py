from contextlib import suppress

from copilot import CopilotClient


class StdioCopilotClient(CopilotClient):
    async def force_stop(self):
        # SDK 2.0.2 reaps the process but leaves its output pipes open, even on failed startup.
        process, transport = self._cli_process, self._client
        await super().force_stop()
        if process is None or process.poll() is None:
            return
        if transport is not None and any(
            reader is not None and reader.is_alive()
            for reader in (transport._read_thread, transport._stderr_thread)
        ):
            return
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                with suppress(OSError):
                    stream.close()
