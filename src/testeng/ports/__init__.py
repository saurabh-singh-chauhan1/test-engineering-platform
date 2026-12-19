"""Ports: the interfaces the core depends on. Adapters in `testeng.adapters` implement them.

Everything outside the domain talks to the outside world through one of these, so tests can swap in fakes
(a scripted LLM, an in-memory store) and deployments can swap implementations (local vs Docker sandbox, SQLite vs
Postgres, Ollama vs Gemini vs Claude) without touching the pipeline.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)
Effort = Literal["low", "medium", "high", "xhigh", "max"]


@dataclass
class ExecResult:
    returncode: int
    stdout: str
    stderr: str
    duration: float
    timed_out: bool = False


class Sandbox(Protocol):
    """Runs a command against a workspace folder, isolated from the host as far as the implementation allows."""

    name: str
    python: str     # how to invoke the interpreter inside the sandbox
    pathsep: str    # PYTHONPATH separator inside the sandbox
    plugin_args: list[str]     # extra pytest -p options for this interpreter
    base_env: dict[str, str]   # environment every command gets

    def run(self, workspace: Path, args: list[str], *, env: dict[str, str], timeout: float) -> ExecResult: ...


class LLM(Protocol):
    def structured(self, *, system: str, prompt: str, schema: type[T], effort: Effort = "medium",
                   max_tokens: int = 16000) -> T: ...
