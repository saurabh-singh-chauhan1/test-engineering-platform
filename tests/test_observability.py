"""Phase 8: traces, Prometheus metrics, JSON logs, and the BugsInPy converter's parsing."""

from __future__ import annotations

import importlib.util
import json
import logging
from pathlib import Path

from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import BaseModel

from testeng.adapters.llm.fake import ScriptedLLM
from testeng.adapters.llm.router import LLMRouter, Provider
from testeng.adapters.store import Store
from testeng.api import create_app
from testeng.config import Settings
from testeng.jobs import InlineQueue
from testeng.observability import JsonFormatter, span
from testeng.service import Platform

EXPORTER = InMemorySpanExporter()
_provider = TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(EXPORTER))
trace.set_tracer_provider(_provider)


class Answer(BaseModel):
    text: str


def test_llm_calls_are_traced_with_genai_attributes():
    EXPORTER.clear()
    router = LLMRouter(Provider("gemini (fast / strong)", ScriptedLLM(lambda *a: {"text": "x"}), cloud=False), None)
    router.call("hard", "classify", system="s", prompt="p", schema=Answer)
    (s,) = [s for s in EXPORTER.get_finished_spans() if s.name == "llm.classify"]
    assert s.attributes["gen_ai.system"] == "gemini" and s.attributes["testeng.tier"] == "hard"
    assert s.attributes["testeng.llm_source"] == "local" and s.attributes["testeng.schema"] == "Answer"


def test_json_logs_carry_the_trace_id():
    rec = logging.LogRecord("testeng", logging.INFO, __file__, 1, "hello %s", ("world",), None)
    with span("work") as sp:
        line = json.loads(JsonFormatter().format(rec))
    assert line["msg"] == "hello world" and line["trace_id"] == format(sp.get_span_context().trace_id, "032x")


def test_metrics_endpoint_and_request_spans(tmp_path):
    cfg = Settings(data_dir=tmp_path, auth=False)
    store = Store(cfg.database_url)
    rid = store.create_run(store.upsert_repo("/r", "r"), commit="", trigger="t", scope={})
    store.update_run(rid, status="done")
    store.add_dead_letter("run_pipeline", [rid], "boom", 4)
    app = create_app(cfg, platform=Platform(cfg, store=store), queue=InlineQueue(lambda: None, cfg))
    EXPORTER.clear()
    body = TestClient(app).get("/metrics").text
    assert 'testeng_runs{status="done"} 1' in body and "testeng_dead_letters 1" in body
    assert "testeng_llm_calls_total" in body          # process counters are exported too
    assert any(s.name == "http GET" and s.attributes["http.target"] == "/metrics"
               for s in EXPORTER.get_finished_spans())


def test_bugsinpy_info_parsing_and_changed_function(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "bugsinpy", Path(__file__).resolve().parents[1] / "benchmarks" / "bugsinpy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    (tmp_path / "bug.info").write_text('python_version="3.8.3"\nbuggy_commit_id="abc123"\n'
                                       'fixed_commit_id="def456"\ntest_file="test/test_utils.py"\n')
    info = mod.read_info(tmp_path / "bug.info")
    assert info["buggy_commit_id"] == "abc123" and info["test_file"] == "test/test_utils.py"
    fixed = "def a():\n    return 1\n\n\nclass K:\n    def m(self):\n        return 2\n"
    buggy = fixed.replace("return 2", "return 3")
    assert mod.changed_function(fixed, buggy) == "K.m"
    assert mod.changed_function(fixed, fixed) is None


def test_bugsinpy_extract_commit_without_shell(tmp_path):
    import subprocess

    spec = importlib.util.spec_from_file_location(
        "bugsinpy2", Path(__file__).resolve().parents[1] / "benchmarks" / "bugsinpy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    repo = tmp_path / "r"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=t"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "pkg").mkdir()
    (repo / "pkg" / "m.py").write_text("def f():\n    return 1\n")
    subprocess.run(git + ["add", "."], check=True)
    subprocess.run(git + ["commit", "-qm", "one"], check=True)
    first = subprocess.run(git + ["rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    (repo / "pkg" / "m.py").write_text("def f():\n    return 2\n")
    subprocess.run(git + ["commit", "-qam", "two"], check=True)
    mod.extract_commit(repo, first, tmp_path / "out")
    assert (tmp_path / "out" / "pkg" / "m.py").read_text() == "def f():\n    return 1\n"
