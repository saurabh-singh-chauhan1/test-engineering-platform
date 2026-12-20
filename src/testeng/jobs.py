"""Background jobs and the queue port.

Job logic lives here once; two queue adapters run it:
- `ArqQueue` (platform mode): Redis + arq workers, possibly many machines.
- `InlineQueue` (local mode and tests): a worker thread in the API process, same semantics.

Semantics, identical in both:
- Idempotent: a job id per unit of work (`run:<id>`), so a double click or a retried webhook enqueues it once, and
  every job is safe to re-run (the pipeline resumes from its checkpoint).
- Transient failures (model overloaded, network, worker crash) retry with exponential backoff.
- An exhausted free-tier quota pauses the run and schedules `resume_run` just after the quota resets (midnight
  Pacific time). An exhausted per-run budget pauses it until a person resumes it.
- A job that keeps failing lands in the dead-letter table and its run is marked failed.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from .adapters.llm.errors import BudgetExhausted, LLMError, ModelUnavailable, QuotaExhausted
from .config import Settings
from .observability import JOBS as JOB_OUTCOMES

log = logging.getLogger(__name__)
JOBS = ("run_pipeline", "resume_run", "flaky_scan", "open_pr")


class JobQueue(Protocol):
    async def enqueue(self, job: str, *args, job_id: str | None = None,
                      defer_until: datetime | None = None) -> bool: ...


@dataclass
class Outcome:
    status: str                     # done | retry | reschedule | paused | dead
    delay_s: float = 0.0            # retry
    at: datetime | None = None      # reschedule
    job: str = ""                   # reschedule: which job
    error: str = ""


def next_quota_reset(now: datetime | None = None) -> datetime:
    """Five minutes after the next midnight in Pacific time, when Gemini's free daily quotas reset."""
    pt = ZoneInfo("America/Los_Angeles")
    now = (now or datetime.now(UTC)).astimezone(pt)
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
    return midnight.astimezone(UTC)


def backoff(attempt: int, base: float = 30.0, cap: float = 900.0) -> float:
    return min(cap, base * 2 ** (attempt - 1))


def execute_job(platform_factory: Callable[[], object], job: str, args: list, *, attempt: int,
                max_tries: int) -> Outcome:
    """Run one job attempt and decide what happens next. `platform_factory` makes a fresh Platform per job, so
    concurrent jobs never share LLM counters or sandbox containers."""
    platform = platform_factory()
    try:
        if job in ("run_pipeline", "resume_run"):
            run_id = args[0]
            run = platform.store.get_run(run_id)
            if run["status"] == "done":
                return Outcome("done")
            platform.execute(run_id, resume=True)
            if str(run.get("trigger", "")).startswith("github:pr"):
                from .github.prbot import comment_on_pull

                comment_on_pull(platform, run_id)
        elif job == "flaky_scan":
            repo_id, runs = args
            platform.flaky_scan(platform.store.repo(repo_id)["location"], runs=runs)
        elif job == "open_pr":
            from .github.prbot import open_pull_request

            open_pull_request(platform, args[0])
        else:
            raise ValueError(f"unknown job {job}")
        return Outcome("done")
    except QuotaExhausted as e:
        at = next_quota_reset()
        log.warning("%s %s: quota exhausted, resuming at %s", job, args, at.isoformat())
        return Outcome("reschedule", at=at, job="resume_run", error=str(e))
    except BudgetExhausted as e:
        return Outcome("paused", error=str(e))
    except LLMError as e:
        if not isinstance(e, ModelUnavailable):  # missing key, refusal, bad model name: retrying cannot help
            return Outcome("paused", error=str(e))
        return _retry_or_dead(platform, job, args, attempt, max_tries, e)
    except Exception as e:  # noqa: BLE001 - every other failure is either retried or dead-lettered
        return _retry_or_dead(platform, job, args, attempt, max_tries, e)
    finally:
        close = getattr(platform, "close", None)
        if close:
            close()


def _retry_or_dead(platform, job: str, args: list, attempt: int, max_tries: int, e: Exception) -> Outcome:
    err = f"{type(e).__name__}: {e}"
    if attempt < max_tries:
        log.warning("%s %s failed (attempt %s/%s): %s", job, args, attempt, max_tries, err)
        return Outcome("retry", delay_s=backoff(attempt), error=err)
    platform.store.add_dead_letter(job, list(args), err, attempt)
    if job in ("run_pipeline", "resume_run"):
        try:
            platform.store.update_run(args[0], status="failed", error=f"gave up after {attempt} attempts: {err}")
        except KeyError:
            pass
    return Outcome("dead", error=err)


# --------------------------------------------------------------------------- inline adapter
class InlineQueue:
    """Runs jobs on one background thread of this process. `sync=True` runs them immediately (tests)."""

    def __init__(self, platform_factory: Callable[[], object], cfg: Settings, *, sync: bool = False,
                 backoff_scale: float = 1.0):
        self.factory = platform_factory
        self.cfg = cfg
        self.sync = sync
        self.scale = backoff_scale
        self._active: set[str] = set()
        self._lock = threading.Lock()
        self.history: list[tuple[str, tuple, Outcome]] = []

    @property
    def busy(self) -> bool:
        """A job is running or waiting (small hosts run one at a time)."""
        with self._lock:
            return bool(self._active)

    async def enqueue(self, job: str, *args, job_id: str | None = None, defer_until: datetime | None = None) -> bool:
        key = job_id or f"{job}:{args}"
        with self._lock:
            if key in self._active:
                return False
            self._active.add(key)
        delay = max(0.0, (defer_until - datetime.now(UTC)).total_seconds()) if defer_until else 0.0
        if self.sync and delay == 0:
            await asyncio.to_thread(self._work, key, job, args)
        else:
            threading.Timer(delay, self._work, (key, job, args)).start()
        return True

    def _work(self, key: str, job: str, args: tuple) -> None:
        try:
            for attempt in range(1, self.cfg.job_max_tries + 1):
                out = execute_job(self.factory, job, list(args), attempt=attempt, max_tries=self.cfg.job_max_tries)
                JOB_OUTCOMES.labels(job, out.status).inc()
                self.history.append((job, args, out))
                if out.status != "retry":
                    break
                time.sleep(out.delay_s * self.scale)
        finally:
            with self._lock:
                self._active.discard(key)
        if out.status == "reschedule":
            threading.Timer(max(0.0, (out.at - datetime.now(UTC)).total_seconds()), self._work,
                            (f"{out.job}:{args[0]}", out.job, (args[0],))).start()


# --------------------------------------------------------------------------- arq adapter
class ArqQueue:
    def __init__(self, redis_url: str):
        self.redis_url = redis_url
        self._pool = None

    async def _get(self):
        if self._pool is None:
            from arq import create_pool
            from arq.connections import RedisSettings

            self._pool = await create_pool(RedisSettings.from_dsn(self.redis_url))
        return self._pool

    async def enqueue(self, job: str, *args, job_id: str | None = None, defer_until: datetime | None = None) -> bool:
        pool = await self._get()
        result = await pool.enqueue_job(job, *args, _job_id=job_id, _defer_until=defer_until)
        return result is not None   # None: a job with this id is already queued or running

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.aclose()


def make_queue(cfg: Settings, platform_factory: Callable[[], object]) -> JobQueue:
    if cfg.queue == "arq":
        return ArqQueue(cfg.redis_url)
    if cfg.queue == "inline":
        return InlineQueue(platform_factory, cfg)
    raise ValueError(f"unknown TESTENG_QUEUE '{cfg.queue}' (use inline or arq)")
