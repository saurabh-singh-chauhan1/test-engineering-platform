"""The run pipeline as a LangGraph state machine, checkpointed after every node (SQLite locally, Postgres in platform mode).

    prepare -> baseline -> prioritize -> target (once per target, loops) -> finalize

State is deliberately tiny (run id and a cursor): everything heavy lives in the run folder and the store, so a
checkpoint is a few bytes and every node can rebuild what it needs. A run that stops (quota, budget, crash)
resumes at the node that failed; the target being processed is redone from a clean slate and its earlier LLM calls
are replayed from the cache, so resuming costs no extra quota.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph


class RunState(TypedDict, total=False):
    run_id: str
    index: int    # next target to process
    total: int    # number of targets


Node = Callable[[RunState], dict]


def _route(state: RunState) -> str:
    return "target" if state.get("index", 0) < state.get("total", 0) else "finalize"


def make_checkpointer(database_url: str, sqlite_path: Path):
    """Postgres when the platform runs on Postgres (any worker can resume any run), else a local SQLite file."""
    if database_url.startswith("postgresql"):
        import psycopg
        from langgraph.checkpoint.postgres import PostgresSaver
        from psycopg.rows import dict_row

        conn = psycopg.connect(database_url.replace("postgresql+psycopg://", "postgresql://"), autocommit=True,
                               prepare_threshold=0, row_factory=dict_row)
        saver = PostgresSaver(conn)
        saver.setup()
        return saver
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    return SqliteSaver(sqlite3.connect(str(sqlite_path), check_same_thread=False))


def build_graph(nodes: dict[str, Node], checkpointer):
    g = StateGraph(RunState)
    for name in ("prepare", "baseline", "prioritize", "target", "finalize"):
        g.add_node(name, nodes[name])
    g.add_edge(START, "prepare")
    g.add_edge("prepare", "baseline")
    g.add_edge("baseline", "prioritize")
    g.add_conditional_edges("prioritize", _route, ["target", "finalize"])
    g.add_conditional_edges("target", _route, ["target", "finalize"])
    g.add_edge("finalize", END)
    return g.compile(checkpointer=checkpointer)
