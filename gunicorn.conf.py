timeout = 210
graceful_timeout = 210


def post_worker_init(worker):
    from study.simulation.oral_jobs import wake

    wake()


def worker_exit(server, worker):
    # Gunicorn also runs this hook in the arbiter, which never loads Django.
    if not worker.booted:
        return
    from study.simulation.oral_jobs import release
    from study.views.writing_simulation import release_evaluations

    release()
    release_evaluations()
