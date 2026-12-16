import os


timeout = 210
graceful_timeout = 210

# Share Django, the catalogue and the Copilot SDK on the free Render instance,
# including deployments with the old WEB_CONCURRENCY=2 dashboard setting.
if os.environ.get("RENDER") == "true" or os.environ.get("RENDER_SERVICE_ID"):
    workers = 1
    threads = 4


def post_worker_init(worker):
    from study.simulation.oral_jobs import wake
    from study.views.writing_simulation import evaluations

    wake()
    evaluations.wake()


def worker_exit(server, worker):
    # Gunicorn also runs this hook in the arbiter, which never loads Django.
    if not worker.booted:
        return
    from study.simulation.oral_jobs import release
    from study.views.writing_simulation import evaluations

    release()
    evaluations.stop()
