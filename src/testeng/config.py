"""Central settings. Every value can be overridden with an environment variable or a .env file.

LLM tiers:
  TESTENG_LLM_BULK  - writes and fixes tests. Default `ollama:qwen2.5-coder:7b` (local, free).
                      If Ollama is not reachable, bulk work falls back to the hard provider's fast model.
  TESTENG_LLM_HARD  - classifies ambiguous failures and takes over tests the bulk model failed on.
                      `gemini` (free tier, default), `anthropic`, or `ollama:<model>` for fully local runs.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _env(name: str, default: str) -> str:
    return os.getenv(name) or default


def _int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


def _flag(name: str, default: str) -> bool:
    return _env(name, default).strip().lower() not in ("0", "false", "no", "off")


@dataclass(frozen=True)
class Settings:
    # ---- LLMs
    llm_bulk: str = field(default_factory=lambda: _env("TESTENG_LLM_BULK", "ollama:qwen2.5-coder:7b"))
    llm_hard: str = field(default_factory=lambda: _env("TESTENG_LLM_HARD", "gemini"))
    ollama_host: str = field(default_factory=lambda: _env("OLLAMA_HOST", "http://localhost:11434"))
    ollama_timeout_s: int = field(default_factory=lambda: _int("TESTENG_OLLAMA_TIMEOUT", 300))
    gemini_model: str = field(default_factory=lambda: _env("TESTENG_GEMINI_MODEL", "gemini-3.6-flash"))
    gemini_fast_model: str = field(default_factory=lambda: _env("TESTENG_GEMINI_FAST_MODEL", "gemini-3.5-flash-lite"))
    gemini_rpm: int = field(default_factory=lambda: _int("TESTENG_GEMINI_RPM", 8))
    gemini_thinking: str = field(default_factory=lambda: _env("TESTENG_GEMINI_THINKING", "low").lower())
    gemini_timeout_s: int = field(default_factory=lambda: _int("TESTENG_GEMINI_TIMEOUT", 180))
    claude_model: str = field(default_factory=lambda: _env("TESTENG_CLAUDE_MODEL", "claude-opus-5-5"))
    cache_enabled: bool = field(default_factory=lambda: _flag("TESTENG_CACHE", "1"))
    llm_cache_dir: str = field(default_factory=lambda: _env("TESTENG_LLM_CACHE_DIR", ""))
    # Replay: answer only from the LLM cache (recorded eval runs in CI); a miss is an error, never an API call.
    llm_replay: bool = field(default_factory=lambda: _flag("TESTENG_LLM_REPLAY", "0"))
    # Max calls to cloud providers in one run (bulk fallback included). The run pauses, and can be resumed, when hit.
    run_budget_calls: int = field(default_factory=lambda: _int("TESTENG_RUN_BUDGET_CALLS", 50))

    # ---- sandbox
    sandbox: str = field(default_factory=lambda: _env("TESTENG_SANDBOX", "local").lower())  # local | docker
    # Interpreter that runs the target repo's tests in local mode. Default: this platform's own venv.
    python: str = field(default_factory=lambda: _env("TESTENG_PYTHON", ""))
    docker_image: str = field(default_factory=lambda: _env("TESTENG_DOCKER_IMAGE", "testeng-runner:py312"))
    docker_cpus: str = field(default_factory=lambda: _env("TESTENG_DOCKER_CPUS", "2"))
    docker_memory: str = field(default_factory=lambda: _env("TESTENG_DOCKER_MEMORY", "1g"))
    suite_timeout_s: int = field(default_factory=lambda: _int("TESTENG_SUITE_TIMEOUT", 600))
    test_timeout_s: float = field(default_factory=lambda: _float("TESTENG_TEST_TIMEOUT", 2.0))
    # JS/TS track (Phase 9b): the Docker sandbox image and memory for Jest + StrykerJS
    node_image: str = field(default_factory=lambda: _env("TESTENG_NODE_IMAGE", "testeng-node-runner:24"))
    node_memory: str = field(default_factory=lambda: _env("TESTENG_NODE_MEMORY", "2g"))
    # Integration runs: the database server the platform starts for tests that need PostgreSQL (needs Docker)
    postgres_image: str = field(default_factory=lambda: _env("TESTENG_POSTGRES_IMAGE", "postgres:17-alpine"))

    # ---- pipeline
    top: int = field(default_factory=lambda: _int("TESTENG_TOP", 5))
    max_attempts: int = field(default_factory=lambda: _int("TESTENG_MAX_ATTEMPTS", 3))
    # Extra writing rounds per target aimed at surviving mutants and uncovered lines.
    max_rounds: int = field(default_factory=lambda: _int("TESTENG_MAX_ROUNDS", 2))
    determinism_runs: int = field(default_factory=lambda: _int("TESTENG_DETERMINISM_RUNS", 5))
    max_mutants: int = field(default_factory=lambda: _int("TESTENG_MAX_MUTANTS", 30))
    hard_after_attempts: int = field(default_factory=lambda: _int("TESTENG_HARD_AFTER", 2))
    # Spec audit of passing tests (one hard-model call per function with a docstring): catches tests that assert
    # the code's behaviour where it contradicts the documentation, i.e. tests that would lock a bug in.
    spec_audit: bool = field(default_factory=lambda: _flag("TESTENG_SPEC_AUDIT", "1"))
    bug_min_confidence: float = field(default_factory=lambda: _float("TESTENG_BUG_MIN_CONFIDENCE", 0.6))
    churn_days: int = field(default_factory=lambda: _int("TESTENG_CHURN_DAYS", 180))
    # Phase 3 code index: hybrid (BM25 + local embeddings) | bm25 | off (AST-only context)
    rag: str = field(default_factory=lambda: _env("TESTENG_RAG", "hybrid").lower())
    generated_dir: str = field(default_factory=lambda: _env("TESTENG_TEST_DIR", "tests/testeng"))

    # ---- platform (API + workers)
    queue: str = field(default_factory=lambda: _env("TESTENG_QUEUE", "inline").lower())  # inline | arq
    redis_url: str = field(default_factory=lambda: _env("TESTENG_REDIS_URL", "redis://localhost:6379"))
    worker_concurrency: int = field(default_factory=lambda: _int("TESTENG_WORKER_CONCURRENCY", 2))
    job_max_tries: int = field(default_factory=lambda: _int("TESTENG_JOB_MAX_TRIES", 4))
    secret: str = field(default_factory=lambda: _env("TESTENG_SECRET", ""))
    auth: bool = field(default_factory=lambda: _flag("TESTENG_AUTH", "1"))
    # Public demo: requests without a token may read (viewer role); starting anything still needs a key.
    public_viewer: bool = field(default_factory=lambda: _flag("TESTENG_PUBLIC_VIEWER", "0"))
    cors_origins: str = field(default_factory=lambda: _env("TESTENG_CORS_ORIGINS", "http://localhost:5173"))
    # Docker sandbox from inside a worker container: mount the run's folder from this named volume (subpath mount)
    docker_volume: str = field(default_factory=lambda: _env("TESTENG_DOCKER_VOLUME", ""))

    # ---- GitHub (Phase 6): a token (PAT or Actions GITHUB_TOKEN) or a GitHub App
    github_api: str = field(default_factory=lambda: _env("TESTENG_GITHUB_API", "https://api.github.com"))
    github_token: str = field(default_factory=lambda: _env("GITHUB_TOKEN", ""))
    github_app_id: str = field(default_factory=lambda: _env("GITHUB_APP_ID", ""))
    github_private_key_path: str = field(default_factory=lambda: _env("GITHUB_PRIVATE_KEY_PATH", ""))
    github_webhook_secret: str = field(default_factory=lambda: _env("GITHUB_WEBHOOK_SECRET", ""))
    github_client_id: str = field(default_factory=lambda: _env("GITHUB_CLIENT_ID", ""))
    github_client_secret: str = field(default_factory=lambda: _env("GITHUB_CLIENT_SECRET", ""))
    github_web: str = field(default_factory=lambda: _env("TESTENG_GITHUB_WEB", "https://github.com"))
    public_url: str = field(default_factory=lambda: _env("TESTENG_PUBLIC_URL", "http://localhost:8000"))

    # ---- storage
    data_dir: Path = field(default_factory=lambda: Path(_env("TESTENG_DATA_DIR", "data")))
    db_url: str = field(default_factory=lambda: _env("TESTENG_DB_URL", ""))

    @property
    def database_url(self) -> str:
        return self.db_url or f"sqlite:///{(self.data_dir / 'testeng.db').as_posix()}"

    @property
    def checkpoint_path(self) -> Path:
        return self.data_dir / "checkpoints.db"

    @property
    def cache_dir(self) -> Path:
        return Path(self.llm_cache_dir) if self.llm_cache_dir else self.data_dir / "llm_cache"

    @property
    def embeddings_path(self) -> Path:
        return self.data_dir / "embeddings.db"

    @property
    def usage_path(self) -> Path:
        return self.data_dir / "usage.json"

    @property
    def runs_dir(self) -> Path:
        return self.data_dir / "runs"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.runs_dir, self.cache_dir):
            d.mkdir(parents=True, exist_ok=True)


settings = Settings()
