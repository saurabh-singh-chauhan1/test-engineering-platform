"""arq worker: `testeng worker` (or `arq testeng.worker.WorkerSettings`).

Each job runs the shared job logic (`jobs.execute_job`) on a thread, so the event loop stays free for arq's
heartbeats, and gets a fresh Platform (its own LLM counters and sandbox containers) sharing one Store.
"""

from __future__ import annotations

import asyncio
import os

from arq import Retry
from arq.connections import RedisSettings
from prometheus_client import start_http_server

from .adapters.store import Store
from .config import Settings, settings
from .jobs import execute_job
from .observability import JOBS, setup_logging, setup_tracing


async def startup(ctx: dict) -> None:
    if getattr(os, "geteuid", lambda: -1)() == 0:
        os.umask(0)  # files the worker writes into workspaces stay writable for the sandbox's non-root user
    setup_logging()
    setup_tracing("testeng-worker")
    port = int(os.getenv("TESTENG_METRICS_PORT", "9100"))
    if port:
        start_http_server(port)  # this worker's counters (LLM calls, sandbox time, jobs) for Prometheus
    cfg = Settings()
    cfg.ensure_dirs()
    ctx["cfg"] = cfg
    ctx["store"] = Store(cfg.database_url)


def _factory(ctx: dict):
    from .service import Platform

    return lambda: Platform(ctx["cfg"], store=ctx["store"])


async def _run(ctx: dict, job: str, *args):
    cfg: Settings = ctx["cfg"]
    attempt = ctx.get("job_try", 1)
    out = await asyncio.to_thread(execute_job, _factory(ctx), job, list(args), attempt=attempt,
                                  max_tries=cfg.job_max_tries)
    JOBS.labels(job, out.status).inc()
    if out.status == "retry":
        raise Retry(defer=out.delay_s)
    if out.status == "reschedule":
        await ctx["redis"].enqueue_job(out.job, args[0], _job_id=f"{out.job}:{args[0]}:{out.at.date()}",
                                       _defer_until=out.at)
    return {"status": out.status, "error": out.error}


async def run_pipeline(ctx: dict, run_id: str):
    return await _run(ctx, "run_pipeline", run_id)


async def resume_run(ctx: dict, run_id: str):
    return await _run(ctx, "resume_run", run_id)


async def flaky_scan(ctx: dict, repo_id: int, runs: int = 10):
    return await _run(ctx, "flaky_scan", repo_id, runs)


async def open_pr(ctx: dict, run_id: str):
    return await _run(ctx, "open_pr", run_id)


class WorkerSettings:
    functions = [run_pipeline, resume_run, flaky_scan, open_pr]
    on_startup = startup
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = settings.worker_concurrency
    max_tries = settings.job_max_tries
    job_timeout = 6 * 3600     # a large repo with many targets can take hours
    keep_result = 3600
    health_check_interval = 30
