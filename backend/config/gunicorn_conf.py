"""Gunicorn server configuration with Prometheus multiprocess worker cleanup."""

import os


def child_exit(server, worker):
    """Remove dead worker Prometheus metric shards when Gunicorn recycles a worker."""
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        from prometheus_client import multiprocess

        multiprocess.mark_process_dead(worker.pid)
