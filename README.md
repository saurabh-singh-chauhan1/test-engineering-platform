# 🧪 Autonomous Test Engineering Platform

A platform that finds untested and risky code in a repository, writes unit and end-to-end tests for it, and **proves the tests are useful**: each one must pass reliably, add coverage or catch injected bugs (mutation testing), and must not lock in a bug. It reports suspected code bugs with reproducing tests, finds and explains flaky tests, heals end-to-end tests broken by UI changes, and opens pull requests with the accepted tests.

> **Status:** ✅ Phases 1-8 built: CLI, gates, mutation testing, code RAG, flaky detective, platform (API, Postgres,
> Redis workers, Docker sandboxes), GitHub integration, React dashboard, Playwright E2E + healing, evals and
> observability. Phase 9: the integration-test writer and a JS/TS track (Jest + StrykerJS, CLI) are built;
> JS/TS in the platform and Java are next. 144 tests.
> See the [Roadmap](#-roadmap).

---

## 📌 Table of Contents
- [Why this project](#-why-this-project)
- [Core principle](#-core-principle-no-test-accepted-on-the-llms-word)
- [Features](#-features)
- [What a run does](#-what-a-run-does)
- [Architecture](#-architecture)
- [The test-generation pipeline](#-the-test-generation-pipeline)
- [Agents](#-agents)
- [RAG design](#-rag-design)
- [Software engineering concepts covered](#-software-engineering-concepts-covered)
- [Tech stack](#-tech-stack)
- [Data model](#-data-model)
- [API](#-api)
- [Project structure](#-project-structure)
- [Getting started](#-getting-started)
- [Configuration](#-configuration)
- [Usage](#-usage)
- [Sandbox security](#-sandbox-security)
- [Free-tier strategy](#-free-tier-strategy)
- [Evaluation](#-evaluation)
- [What has been verified](#-what-has-been-verified)
- [Roadmap](#-roadmap)
- [Responsible use](#-responsible-use)
- [Changelog](#-changelog)

---

## 💡 Why this project
Most AI test generators stop at "the LLM wrote a test and it passes." A test that passes but checks nothing is worse than no test, because it gives false confidence; a test that passes because it asserts the *buggy* behaviour is worse still, because it blocks the fix. This platform treats test generation as an **engineering problem with measurable outcomes**:

| Question | How the platform answers it |
|---|---|
| Does the test run? | Executed in an isolated sandbox |
| Is it reliable? | Re-run several times in seeded random orders with different hash seeds |
| Does it test new code? | Per-test line and branch coverage (coverage.py dynamic contexts) |
| Does it actually catch bugs? | Mutation testing: it must fail on injected bugs the existing tests miss |
| Is the code under test wrong? | Failures are triaged; a *code bug* needs a verbatim spec quote and a reproducing failure, and is reported, never "fixed" by weakening the test |
| Does it lock a bug in? | Tests that assert a result a confirmed bug report disputes are rejected; the eval harness measures this |

---

## 🛡 Core principle: no test accepted on the LLM's word
A generated test function is kept only if it passes every **acceptance gate** ([ADR 0002](docs/adr/0002-acceptance-gates-and-set-cover.md)):

1. **Runs:** parses, imports and executes in the sandbox (with a socket/subprocess guard).
2. **Passes:** or its failure is a verified code bug, reported separately with a reproducing test; a multi-case test that exposes a bug keeps its other cases (the Fixer drops only the bug case).
3. **Deterministic:** passes 5 times in seeded shuffled orders with different `PYTHONHASHSEED`s.
4. **Adds value:** covers lines/branches nothing covered before, or kills surviving mutants.
5. **Clean:** Ruff-clean (incl. "comparison without assert"), no side effects (static policy + runtime guard), within the time budget, at least one assertion.
6. **Not redundant:** chosen by a greedy set cover over coverage items and mutant kills; a test adding nothing new is dropped.
7. **Not bug-locking:** a **spec audit** (one strong-model call per documented function) lists passing assertions that contradict the docstring, each with a verbatim quote and a literal call; a probe test with the documented value runs in the sandbox, and if the code really violates its spec the probe becomes a bug report and the test goes back to the Fixer to drop that case. Tests checking a call a confirmed bug report disputes are rejected too.

Failing tests are triaged (rules first, the LLM only for ambiguous cases) and test mistakes go to the Fixer, whose changes are refused if they weaken the test (fewer checks, `assert True`, skips, broad `pytest.raises(Exception)`, swallowed exceptions).

---

## ✨ Features
| Module | Description | Phase |
|---|---|---|
| **Repo Analyzer** | Clones or copies a repo, detects layout and dependencies, measures per-test baseline coverage | 1 ✅ |
| **Risk Prioritizer** | Coverage gap × McCabe complexity × git churn; `--changed <ref>` limits to functions a branch changed | 2 ✅ |
| **Unit Test Writer** | pytest tests with boundaries, error paths and parametrize, from a rich context (below) | 1 ✅ |
| **Property-Based Tests** | Hypothesis properties for pure functions, automatically derandomized so they pass the determinism gate | 2 ✅ |
| **Mutation Judge** | Own AST mutation engine scoped to the target function; later rounds aim at surviving mutants | 2 ✅ |
| **Failure Classifier + Bug Reporter** | Rules + LLM; code-bug claims need a verified spec quote and a reproducing failure | 2 ✅ |
| **Code index (RAG)** | tree-sitter chunks, call graph, hybrid BM25 + local embeddings, bug history from fix commits | 3 ✅ |
| **Flaky Test Detective** | Shuffled re-runs; decides order / hash-order / intrinsic causes by experiment; finds polluters by bisection | 4 ✅ |
| **Platform** | FastAPI, Postgres + Alembic, Redis + arq workers, Docker sandbox pool, API keys / JWT / roles | 5 ✅ |
| **GitHub** | App or token auth, HMAC webhooks (PR → run on changed functions), PR bot, metric comments, Action, OAuth sign-in | 6 ✅ |
| **Dashboard** | React + Vite + Recharts: repos, runs (live progress), tests with gates, bugs with repros, mutants, flaky tests, trends | 6 ✅ |
| **E2E Explorer + Writer** | Playwright crawl (signs in), accessibility-tree map, role-based tests gated by route coverage | 7 ✅ |
| **Self-Healing E2E** | Matches broken locators against the failure-time accessibility tree, verifies by re-running, applies only on approval | 7 ✅ |
| **Evals + operations** | Known-bug benchmark scored against fixed versions, CI gate with recorded replay, OpenTelemetry, Prometheus, JSON logs | 8 ✅ |
| **Integration Test Writer** | Tests across modules with real databases (fresh SQLite file or PostgreSQL database per test, served by the platform on a private network) and faked HTTP | 9 ✅ |
| **JS/TS track** | `testeng js`: tree-sitter analysis of JS/TS, Jest tests through the same gates, StrykerJS kill matrix, doc-comment bug reports ([ADR 0010](docs/adr/0010-js-ts-track.md)) | 9b ✅ (CLI) |

---

## 🔬 What a run does
On the bundled sample repo (`samples/shopcart`, 26% covered, with a planted bug), for one target:

1. **Baseline:** runs the existing suite once under branch coverage with a *context per test*, so it knows which tests execute which lines. `bulk_discount_percent` has 9 lines and 8 branches, and no test runs any of them.
2. **Risk:** ranks every function by coverage gap × complexity × churn; this one is #1.
3. **Mutants:** injects 20 small bugs into that function (`>=` → `>`, `15` → `16`, `return x` → `return None`, ...). The existing tests catch none of them.
4. **Context:** the numbered source, constants, the functions it calls and its real callers (call graph), similar existing tests (style), docs mentioning it and past fix commits in its file.
5. **Gate, per test function:** lint and side-effect policy → run under the guard → failures triaged (rules first, LLM only if ambiguous) → Fixer for test mistakes → 5 shuffled runs → per-test coverage + mutant kills → set cover.
6. **Round 2:** the writer sees the mutants still alive and the lines still uncovered, and adds tests for them.
7. **Bug report:** the test that followed the docstring ("10 or more units get 5%") fails. The classifier calls it a code bug *and quotes the docstring*; the quote is verified in the repo and the failure reproduced twice, so it is reported with a standalone reproducing test.
8. **Final check:** accepted tests run with the whole suite, shuffled, twice; `report.md`, `accepted/`, `patch.diff` and `bugs/*.py` are written. Nothing touches your repo until `testeng apply` or an approved PR.

The offline end-to-end test runs exactly this with a scripted, adversarial LLM (a misspelt name, a network call, a duplicate, an order-sensitive test, the bug) and checks every outcome, in the local and the Docker sandbox. `testeng demo` runs it for you, labelled `demo:scripted-llm`.

---

## 🏗 Architecture

```
  GitHub (webhooks / Action)    CLI (testeng)      Dashboard (React, served by the API)
            │                        │                      │
            └────────────┬───────────┴──────────────────────┘
                         ▼
              ┌─────────────────────┐        ┌──────────────────────┐
              │   API (FastAPI)     │───────▶│ Postgres (Alembic)   │
              │ keys · JWT · roles  │        │ runs, tests, mutants,│
              │ /metrics            │        │ bugs, flaky, users,  │
              └─────────┬───────────┘        │ dead letters, graph  │
                        │ enqueue (job ids)  │ checkpoints          │
                        ▼                    └──────────────────────┘
              ┌─────────────────────┐
              │  Redis (arq queue)  │   inline queue in single-machine mode
              └─────────┬───────────┘
                        ▼
      ┌──────────────────────────────────────────┐
      │ Workers (arq) running LangGraph pipeline │  retries · quota-reset resume · dead letters
      │ prepare → baseline → prioritize →        │
      │ target ×N → finalize                     │
      └───────┬──────────────────┬───────────────┘
              │                  │
              ▼                  ▼
   ┌───────────────────┐  ┌──────────────────────────┐
   │ Sandboxes         │  │ LLM router               │
   │ Docker: no network│  │ Ollama (local, bulk)     │
   │ caps dropped, own │  │ Gemini free tier (hard)  │
   │ run folder only   │  │ Claude (optional)        │
   │ (or local subproc)│  │ cache · budget · replay  │
   └───────────────────┘  └──────────────────────────┘
              │
              ▼
   ┌──────────────────────────────────────────────────────┐
   │ Code index: tree-sitter chunks + call graph + tests  │
   │ + docs + bug-fix commits, BM25 + local embeddings    │
   └──────────────────────────────────────────────────────┘

   Observability: OpenTelemetry traces (→ Jaeger / Langfuse) · Prometheus metrics · JSON logs
```

**Design choices** (ADRs in [docs/adr](docs/adr))
- **Hexagonal architecture** ([0001](docs/adr/0001-hexagonal-architecture.md)): `domain/` is stdlib-only (gates, mutation engine, triage, policy, risk, flakiness rules); adapters implement the `Sandbox`, `LLM`, store, queue and git ports and are swapped in tests.
- **Idempotent jobs** ([0006](docs/adr/0006-platform-queue-and-workers.md)): job ids per unit of work, checkpoints per pipeline step, idempotent writes per target; GitHub redeliveries detected by head SHA.
- **Everything expensive is cached**: LLM responses by prompt hash (also the replay log for resume and for CI evals), embeddings by chunk hash, the dependency image per dependency set.

---

## 🔄 The test-generation pipeline

```
 analyze ─▶ prioritize ─▶ build context (RAG + call graph) ─▶ write tests
                                                                  │
          ┌───────────────────────────────────────────────────────┘
          ▼
   static gates (Ruff, side-effect policy, assertions) ─▶ run in sandbox (guarded)
          │
          ├─fail─▶ triage: rules ─┬─ test bug ─▶ Fixer (no weakening) ─▶ re-run (≤ N)
          │                       ├─ environment ─▶ dropped with reason
          │        LLM (ambiguous)┴─ code bug + verified quote + reproduces ─▶ bug report
          ▼ pass
   determinism (5 shuffled runs) ─▶ per-test coverage + mutant kill matrix
          ▼
   spec audit + probe ─▶ set cover ─▶ bug-locking check ─▶ accept ─▶ next round on survivors ─▶ full-suite check ─▶ PR
```

Implemented as a **LangGraph** state machine checkpointed after every node (SQLite locally, Postgres in platform mode). The state is just a run id and a cursor; a resumed run redoes the interrupted target and its earlier LLM calls come from the cache ([ADR 0004](docs/adr/0004-llm-tiers-and-budget.md)).

---

## 🤖 Agents
| Agent | Responsibility | Key tools | Output |
|---|---|---|---|
| **Orchestrator** | Runs the pipeline, budgets, retries, resume | LangGraph, arq | Run state |
| **Repo Analyzer** | Layout, source roots, dependencies, per-test baseline | `ast`, coverage.py contexts | `RepoProfile`, `Baseline` |
| **Risk Prioritizer** | Coverage gap × complexity × churn | McCabe (ast), git log | Ranked `Target[]` |
| **Context Builder** | Code, callers/callees, similar tests, docs, bug history | Code index (Phase 3) | `TestContext` |
| **Unit / Property Test Writer** | pytest + Hypothesis tests | LLM (bulk tier) | Test file |
| **Failure Classifier** | Test bug, code bug or environment | Rules + LLM (hard tier), quote verification | `FailureVerdict` |
| **Fixer** | Repairs wrong tests, never weakens them | LLM, per-test merge, weakening check | Patched file |
| **Mutation Judge** | Baseline survivors, per-test kill matrix | Own AST engine ([ADR 0003](docs/adr/0003-own-mutation-engine.md)) | Mutation results |
| **Flaky Detective** | Shuffled runs, isolation/hash-seed experiments, polluter bisection, optional LLM explanation | Own pytest plugin | Flaky report |
| **E2E Explorer / Writer** | Crawl, map flows, write role-based Playwright tests | Playwright, accessibility tree | E2E tests |
| **Healer** | Verified locator replacements for approval | Accessibility tree at failure | Patch |
| **PR Bot** | One-commit branch + PR, metric comments | GitHub REST (App or token) | Pull request |

---

## 📚 RAG design
- **Chunks** (tree-sitter): whole functions, methods, class headers and test functions; Markdown sections of docs; one chunk per (fix commit, file) from git history.
- **Graph retrieval:** a call graph built from the same parse resolves `self.method()` to the same class first, then the same file, then the repo; the writer sees a target's real callers and callees in any module.
- **Style matching:** tests that call the target (from the graph) first, then the most similar tests, preferring the matching test module (`test_cart.py` for `cart.py`).
- **Bug history:** fix commits (`fix`, `bug`, `#123`, `regression`, ...) touching the target's file, with their diff hunks.
- **Hybrid search:** BM25 over code-aware tokens (snake_case and camelCase split) + local `bge-small-en-v1.5` embeddings (fastembed, ONNX, cached per chunk hash), fused with reciprocal rank fusion; BM25-only when the model is unavailable.

---

## 🧱 Software engineering concepts covered
| Area | Where it appears |
|---|---|
| **Testing theory** | Coverage (line/branch, per test), mutation testing, property-based testing, test oracles from specs, flaky-test root causes, characterization vs bug-locking tests |
| **Architecture** | Hexagonal / ports and adapters, 9 ADRs |
| **Distributed systems** | Job queue, idempotent workers, retries with backoff, dead-letter table, resumable checkpointed runs, quota-aware rescheduling |
| **Backend** | REST API with OpenAPI, Postgres + Alembic migrations, API keys, JWT, GitHub OAuth, role-based access |
| **Security** | Sandboxed untrusted code (network-less, capability-free containers, per-run volume subpaths), secret stripping, HMAC webhooks, prompt-injection defence (repo content is fenced data; model claims are verified in code) |
| **DevOps** | Docker Compose, multi-job GitHub Actions CI, a published GitHub Action, migrations as a deploy step |
| **Observability** | OpenTelemetry traces with GenAI attributes (Langfuse-ready), Prometheus metrics, JSON logs with trace ids |
| **Quality of the platform itself** | 144 tests, eval gate in CI, dogfooded mutation report |

---

## 🛠 Tech stack
| Layer | Choice |
|---|---|
| Language | Python 3.12 (platform); target repos: Python, JavaScript/TypeScript (Jest) |
| Agent framework | LangGraph (SQLite / Postgres checkpointers) |
| LLMs | Ollama (Qwen2.5-Coder 7B, bulk) · Gemini free tier (hard steps) · Claude (optional); disk cache, per-run budget, replay mode |
| Code analysis | `ast` (functions, McCabe, mutation), tree-sitter (chunks, call graph), git CLI (churn, changed lines, bug history) |
| Test tools | pytest, coverage.py (dynamic contexts), own AST mutation engine, Hypothesis, Ruff, own pytest plugin (results, contexts, shuffle, guard), Playwright + pytest-playwright; JS/TS: Jest (Istanbul coverage, `--randomize`), StrykerJS |
| RAG | rank-bm25 + fastembed (bge-small, ONNX), RRF |
| API | FastAPI, Pydantic v2, PyJWT |
| Database | SQLAlchemy 2 + Alembic; SQLite locally, Postgres in platform mode |
| Queue | Redis + arq (inline queue for single-machine mode) |
| Sandbox | Docker (warm locked-down containers) or local subprocess |
| Dashboard | React 19 + Vite + TypeScript, Recharts |
| CLI | Typer + Rich |
| Observability | OpenTelemetry (OTLP), prometheus-client, JSON logging |
| CI/CD | GitHub Actions, Docker Compose |

---

## 🗃 Data model
```
Repo(id, location, name, language, settings{github})
Run(id, repo_id, commit_sha, trigger, scope, status, stage, error, profile, llm, pr_url, dedupe_key, started_at,
    finished_at)
Target(id, run_id, position, key, file, symbol, risk, reasons, coverage_before, status, metrics, test_path, file_code)
GeneratedTest(id, run_id, target_key, name, path, code, status, reason, gate_results, attempts, items)
MutationResult(id, run_id, target_key, mutant_id, line, operator, description, before, after)
SuspectedBug(id, run_id, target_key, unit, repro_code, explanation, spec_quote, expected, actual, confidence, failure)
RunMetrics(run_id, coverage_before/after, mutation_before/after, accepted, rejected, bugs, llm_calls)
FlakyTest(id, repo_id, test_id, flake_rate, runs, failures, root_cause, polluter, evidence, explanation, fix, status,
          first_seen, last_seen)
User(id, name, role, github_login, tokens_after) · ApiKey(id, user_id, prefix, digest, revoked, last_used) · DeadLetter(id, job, args, error, tries)
```

---

## 🔌 API
OpenAPI docs at `/docs`. All routes except `/health`, `/auth/*` and `/webhooks/github` need `Authorization: Bearer <API key or JWT>`.

| Method | Endpoint | Role | Purpose |
|---|---|---|---|
| `POST` | `/auth/token` | - | Exchange an API key for a JWT |
| `GET` | `/auth/github/login` | - | Dashboard sign-in with GitHub |
| `GET` | `/repos` · `/repos/{id}` | viewer | Repos with last run and flaky counts |
| `POST` | `/repos` | maintainer | Register a repo (folder or git URL, optional GitHub settings) |
| `POST` | `/repos/{id}/runs` | maintainer | Start a run (`kind`: unit or integration, `top`, `changed_since`, `targets`, `ref`) |
| `GET` | `/repos/{id}/trends` | viewer | Coverage and mutation score per finished run |
| `GET` / `POST` | `/repos/{id}/flaky` | viewer / maintainer | Flaky tests / start a scan |
| `GET` | `/runs` · `/runs/{id}` | viewer | Runs; status, stage, metrics, LLM usage |
| `GET` | `/runs/{id}/targets` · `/tests` · `/bugs` · `/mutants` | viewer | Results |
| `GET` | `/runs/{id}/report` · `/patch` · `/events` | viewer | Markdown report, git patch, live progress |
| `POST` | `/runs/{id}/resume` · `/approve` | maintainer | Resume a paused run · open a PR with the accepted tests |
| `POST` | `/webhooks/github` | HMAC | PR events → run on changed functions |
| `GET` | `/metrics` | - | Prometheus |

---

## 📁 Project structure
```
test-engineering-platform/
├── README.md · LICENSE · pyproject.toml · .env.example · Dockerfile · docker-compose.yml
├── .github/workflows/ci.yml        # lint, unit, pipeline/Docker/E2E tests, dashboard build, eval gate, compose boot
├── action/                         # the published GitHub Action
├── docs/adr/ · docs/deploy.md      # 10 ADRs, deployment and operations guide
├── src/testeng/
│   ├── domain/                     # pure core: models, mutation, testcode, policy, gates, risk, triage, flakiness
│   ├── ports/                      # Sandbox and LLM interfaces
│   ├── adapters/                   # llm/ (gemini, claude, ollama, cache, router, fake), sandbox/ (local, docker),
│   │                               # git/, store/ (SQLAlchemy models + repository)
│   ├── analysis/                   # repo profile, functions + complexity, per-test coverage data, integration signals
│   ├── execution/                  # workspace, pytest runner, pytest plugin, mutation runner, Ruff
│   ├── rag/                        # tree-sitter chunks + call graph, hybrid index, bug history
│   ├── agents/                     # context builder, prompts, output schemas
│   ├── pipeline/                   # engine (gates), LangGraph graph, report
│   ├── e2e/                        # explorer, runner + recorder, generator, healer
│   ├── js/                         # JS/TS track: analysis (tree-sitter), Jest/Stryker runner, test-file units, agents, pipeline
│   ├── github/                     # client (App/token), webhooks, PR bot
│   ├── api/                        # FastAPI app
│   ├── migrations/                 # Alembic (shipped in the package)
│   ├── service.py · services.py (databases for integration tests) · jobs.py · worker.py · flaky.py · evals.py
│   │   · observability.py · demo.py · cli.py
├── dashboard/                      # React + Vite + TypeScript + Recharts
├── sandbox-images/                # Docker sandbox images: python-runner, node-runner (JS/TS)
├── samples/                        # shopcart (planted bug), bookstore (integration: SQLite + HTTP, planted bug),
│                                   # flakylab (one flaky test per cause), todo_web (E2E app), jscart (TypeScript, planted bug)
├── benchmarks/                     # known-bug cases (generated), BugsInPy converter
└── tests/                          # 144 tests
```

---

## 🚀 Getting started
```bash
cd test-engineering-platform
uv sync
copy .env.example .env                 # add GEMINI_API_KEY (free: https://aistudio.google.com/apikey)
uv run testeng doctor                  # test tools, Docker, Ollama, API key

# No LLM needed
uv run testeng analyze samples/shopcart --mutation     # coverage, risk ranking, mutation score
uv run testeng flaky samples/flakylab                  # flaky tests and why
uv run testeng demo                                    # full pipeline with a scripted LLM, for the dashboard

# With an LLM
uv run testeng run samples/shopcart --top 3
uv run testeng report <run-id>
cd samples/jscart && npm ci && cd ../..        # JS/TS track: Jest, ts-jest, StrykerJS
uv run testeng js samples/jscart --top 3

# Dashboard (single machine): API + built dashboard on http://localhost:8000
cd dashboard && npm install && npm run build && cd ..
TESTENG_AUTH=0 uv run testeng api

# Full platform (Postgres, Redis, workers, Docker sandboxes): see docs/deploy.md
docker build -t testeng-runner:py312 sandbox-images/python-runner
docker build -t testeng-node-runner:24 sandbox-images/node-runner   # JS/TS track (built on first use too)
docker compose up --build -d
```
Optional: `ollama pull qwen2.5-coder:7b` moves the bulk work to a local model at no cost; `uv run playwright install chromium` for E2E. Tests: `uv run pytest` (`-m "not slow"` for the fast ones).

---

## ⚙ Configuration
All settings are environment variables (or `.env`); [.env.example](.env.example) lists them all.

| Variable | Default | Meaning |
|---|---|---|
| `TESTENG_LLM_BULK` / `TESTENG_LLM_HARD` | `ollama:qwen2.5-coder:7b` / `gemini` | Model tiers ([ADR 0004](docs/adr/0004-llm-tiers-and-budget.md)) |
| `GEMINI_API_KEY` | - | Free-tier key |
| `TESTENG_RUN_BUDGET_CALLS` | 50 | Max uncached cloud calls per invocation |
| `TESTENG_LLM_CACHE_DIR` / `TESTENG_LLM_REPLAY` | data/llm_cache / 0 | Cache location; replay-only mode for CI evals |
| `TESTENG_SANDBOX` | `local` | `local` (trusted repos) or `docker` |
| `TESTENG_RAG` | `hybrid` | `hybrid`, `bm25` or `off` |
| `TESTENG_TOP` · `TESTENG_MAX_ATTEMPTS` · `TESTENG_MAX_ROUNDS` | 5 · 3 · 2 | Targets, fix attempts, writing rounds |
| `TESTENG_DETERMINISM_RUNS` · `TESTENG_MAX_MUTANTS` | 5 · 30 | Gate strength |
| `TESTENG_POSTGRES_IMAGE` | `postgres:17-alpine` | Database the platform starts for integration tests that use PostgreSQL ([ADR 0009](docs/adr/0009-integration-tests.md)) |
| `TESTENG_DB_URL` | `sqlite:///data/testeng.db` | `postgresql+psycopg://...` in platform mode |
| `TESTENG_QUEUE` · `TESTENG_REDIS_URL` | `inline` · `redis://localhost:6379` | `arq` in platform mode |
| `TESTENG_SECRET` · `TESTENG_AUTH` | - · 1 | JWT secret (>= 32 bytes) · auth on/off |
| `TESTENG_DOCKER_VOLUME` | - | Named volume the workers share with sandboxes |
| `GITHUB_TOKEN` or `GITHUB_APP_ID` + `GITHUB_PRIVATE_KEY_PATH` · `GITHUB_WEBHOOK_SECRET` | - | PR bot, webhooks |
| `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` · `TESTENG_PUBLIC_URL` | - | Dashboard GitHub sign-in |
| `OTEL_EXPORTER_OTLP_ENDPOINT` · `TESTENG_LOG_JSON` · `TESTENG_METRICS_PORT` | - · 0 · 9100 | Observability |

---

## 🧭 Usage
```bash
testeng analyze ./repo [--top 10] [--mutation] [--changed main]   # no LLM
testeng mutate ./repo [--top 5 | -t Cart.total]                   # no LLM
testeng run ./repo --top 10 | --changed main | -t parse_quantity  # generate + gate tests
testeng run ./repo --integration                                  # integration tests (DB, HTTP, cross-module)
testeng resume <run-id> · testeng runs · testeng report <run-id> · testeng apply <run-id>
testeng flaky ./repo --runs 20 [--explain]                        # flaky tests, causes, polluters
testeng e2e http://localhost:3000 --login user:pass --reset-url http://localhost:3000/reset
testeng js ./js-repo [--top 5 | -t slugify] [--keep]                # JS/TS: Jest tests + StrykerJS (repo needs `npm ci`)
testeng heal tests/e2e --base-url http://localhost:3000 [--apply]
testeng eval [benchmarks/known_bugs] [--out r.json] [--gate baseline.json]
testeng demo                                                      # scripted-LLM demo data
testeng api · testeng worker · testeng db upgrade
testeng admin create-user <name> --role maintainer [--github login] · testeng admin create-key <name>
testeng comment <run-id> --repo owner/name --pr 12                # for CI
testeng usage · testeng doctor
```
A run writes `data/runs/<run-id>/`: `report.md`, `accepted/`, `patch.diff`, `bugs/`, `events.log` and its `workspace/`. A JS/TS run writes `data/js/<run-id>/`: `report.md`, `result.json`, `accepted/`, `bugs/`.

---

## 🔒 Sandbox security
Generated tests and the target repo are **untrusted code** ([ADR 0005](docs/adr/0005-sandboxing.md)). Every run works on a **copy** of the repo, never your checkout; a git URL is cloned into the run's own folder, and links that point outside the repo are never followed, copied or sent to the LLM. Generated tests are checked statically (no network/process imports, deletes, env changes, sleeps, writes outside `tmp_path`) and run under a guard that blocks sockets and new processes.

- `TESTENG_SANDBOX=local` runs pytest as a subprocess with secrets stripped from its environment and the process tree killed on timeout. It cannot stop malicious code reading your files: **use it only for code you trust.**
- `TESTENG_SANDBOX=docker` runs commands in warm, locked-down containers: no network, CPU/memory/PID limits, non-root user, all capabilities dropped, no-new-privileges, tmpfs `/tmp`, only the run's own folder mounted (a volume subpath when workers are containers), no host environment. Dependencies are installed into a per-dependency-set image, the only step with network access.
- E2E tests need the network to reach the app and run as a local subprocess: point them at local or staging apps, never production.
- Repo content is passed to the LLM as fenced **data**; instructions inside a repo are never followed, and every model claim is checked in code.

---

## 💸 Free-tier strategy
- **Local model first:** Ollama writes and fixes tests at no cost; without it, Gemini's fast model (bigger quota). If a local answer fails (timeout, repeat loop, broken JSON), that one call goes to the hard model, within the budget.
- **Gemini's strong model only for hard steps:** ambiguous failure classification and fixes the bulk model failed twice.
- **Tools before LLMs:** coverage, complexity, mutation, flakiness, risk and E2E exploration use no LLM at all.
- **Caching** by prompt hash, a per-run call budget, and **resume after quota stops** (automatic after the reset in platform mode).

---

## 📊 Evaluation
`testeng eval` ([ADR 0008](docs/adr/0008-evaluation-against-ground-truth.md)) runs the pipeline on known-bug cases (`benchmarks/known_bugs`: 6 bugs that contradict their docstrings + a no-bug control; BugsInPy cases via `benchmarks/bugsinpy.py`) and scores it **against the fixed versions**, not the model's claims:

| Metric | Definition | Target |
|---|---|---|
| Detection rate | Bug cases with a report whose repro fails on buggy **and passes on fixed** | ≥ 30% |
| False report rate | Reports that fail that check (incl. any report on the control) | ≤ 20% |
| Bug-locking rate | Accepted tests that fail on the fixed version (they would block the fix) | 0 |
| Acceptance rate | Accepted / judged generated tests | ≥ 50% |
| Coverage / mutation gain | On the target function | +20 / +15 points |
| Cloud calls per accepted test | Cost on the free tier | tracked |

Record a run with a live model into `benchmarks/llm_cache`, save its results as `benchmarks/eval-baseline.json`, and CI replays it (no API calls) and fails on regressions. The first scripted eval found a real weakness, a bug-locking test that the pipeline accepted, which led to gate 7.

---

## ✅ What has been verified
- **Offline, in tests (144):** the full pipeline with an adversarial scripted LLM, in the local **and** the Docker sandbox; pause on budget and resume; flaky detection on a sample with one flaky test per cause; the REST API with a real run through the job queue; job retry/reschedule/dead-letter semantics; webhooks, PR bot and GitHub App auth against a faked GitHub; GitHub OAuth; Playwright exploration, E2E generation and healing in a real browser; the eval harness against ground truth; tracing and metrics.
- **Live with Docker Compose:** Postgres + Redis + API + arq worker; a flaky scan through the queue with sibling sandbox containers on volume subpaths (correct verdicts, polluter found); a pipeline run whose baseline and risk ranking ran in the Docker sandbox with checkpoints in Postgres, pausing cleanly without an API key; an in-place migration of the live database; the dashboard served by the API, signed in with an API key.
- **Also checked:** the Ollama adapter against a fake Ollama server (structured output, missing model, server down) and the router's fallback when Ollama is unreachable; the CI workflow, the Action and the Compose file validated structurally (this found and fixed a `hashFiles()` in a job-level `if`, which GitHub rejects); the BugsInPy converter on three real PySnooper bugs (it found the changed function of each; this also fixed a Windows-only shell pipeline).
- **Live with Gemini (free tier):** two targets of the sample repo, coverage 26.3% -> 49.7% and mutation score 0% -> 100%, 4 tests accepted. That first live run exposed a real weakness: the model wrote `(10, 0)` for `bulk_discount_percent`, copying the code instead of the docstring, and the test was accepted, locking the planted bug in. The spec audit was added in response; on the re-run the live model flagged the case, the probe confirmed the violation, the planted bug was reported with the docstring quoted, and the contradicting cases were dropped (mutation score 95%: the one survivor is the bug's own fix, `> 10` -> `>= 10`). The same run also found and fixed two migration bugs (adopting a database made before migrations; an empty `alembic_version` left by a crashed SQLite upgrade).
- **Live eval with Gemini** (`benchmarks/eval-baseline.json`, recorded answers in `benchmarks/llm_cache`): 6 of 6 known bugs detected and confirmed against the fixed versions, 0 false reports (including the no-bug control), 0 bug-locking tests, 62.5% of generated tests accepted, +93 points line coverage and +81 points mutation score on the target functions, 1.6 cloud calls per accepted test. Replaying the recording (what CI runs) is deterministic: two replays gave identical metrics and the gate passes. Getting there fixed three issues the live eval exposed: multi-case tests that exposed a bug were discarded whole (now the bug case is split out), duplicate reports (now merged), and a Fixer that flipped an expected value to the buggy one (now caught by a deterministic, parametrize-aware check that removes just that row). It also found that Hypothesis prints absolute workspace paths, which made prompts differ between runs (now stripped).
- **Live on the full platform:** the run that had paused without a key was resumed through the API: Redis -> arq worker -> Docker sandboxes -> Gemini -> Postgres. It hit a crash on non-literal expected values (`Decimal('40')`), was retried automatically across a worker redeploy with the fix, and finished: coverage 26.3% -> 45.1%, mutation score 0% -> 97%, 4 tests accepted, the planted bug reported.
- **Live with a local model only (Ollama `qwen2.5-coder:7b` for every tier, 0 cloud calls):** two targets of the sample repo, coverage 26.3% -> 42.3%, mutation score 0% -> 97%, 4 tests accepted, the planted bug reported with the docstring quoted. It found two small issues, both fixed: empty Expected/Actual lines in the report (small models leave them blank), and the run header calling the local model a "fast model".
- **Live PR bot (token auth) against GitHub.com:** on a private sandbox repo, the bot opened a real pull request from a new `testeng/<run-id>` branch with the 2 accepted test files, the metrics table and the suspected bug in the body, and posted the metrics comment.
- **Live on BugsInPy (PySnooper 1-3, Docker sandbox, Ollama + Gemini):** 0 of 3 bugs detected, 0 false reports, 8 tests accepted, +57 points line coverage and +62 points mutation score on the target functions. None of the three functions has a docstring, so no bug can be backed by a quoted spec, which is by design. The run exposed an eval-harness bug, now fixed: it scored accepted tests against the fixed version on the host with the platform's own Python. That ran third-party code outside the sandbox, and a missing dependency (`future`) made a correct test count as bug-locking. Re-scored in Docker from the recorded answers (0 API calls), bug-locking is 0.
- **JS/TS track, offline (tests):** on `samples/jscart` with an adversarial scripted LLM, in the local and the Docker sandbox: planted bug reported with its doc quote, bug-locking test dropped by the audit probe, order-dependent pair rejected as flaky, `Math.random` stopped by the policy, misspelt name fixed, duplicate rejected as redundant, StrykerJS kills 9 -> 17 of 19.
- **JS/TS track, live with a local model only (Ollama `qwen2.5-coder:7b`, 21 local calls, 0 cloud):** 3 targets of `samples/jscart`, 10 tests accepted, all passing with the full suite. StrykerJS kills 0 -> 18 of 19 (`shippingCents`), 0 -> 4 of 14 (`truncate`), 9 -> 17 of 19 (`bulkDiscountPercent`); statement lines 7 of 7, 3 of 5 and 7 of 7 covered. No accepted test locks the planted bug in, but the bug was not reported either: the 7B model called it a code bug twice without the required spec quote, so the claim was discarded. That is by design: no quote, no report. With Gemini as the hard model the quote is normally given.
- **Integration tests, live (`samples/bookstore`, Docker sandbox, Ollama + Gemini):** `reserve` and `checkout` (SQLite, calls to other modules, an HTTP rate service): coverage 8.3% -> 75.0%, mutation score 0% -> 89%, 8 tests accepted, the planted bug in `reserve` reported with the docstring quoted, and the one test that locked it in dropped. The only surviving `reserve` mutant is the bug's own fix (`<=` -> `<`). Getting there fixed four issues the live runs exposed: a failed local-model call (a timeout, Ollama's "token repeat limit", broken JSON) paused the whole run, and now goes to the hard model; a later round imported a name the file already imported, so ruff (F811) rejected every new test; tests opened a raw `sqlite3` connection without the repo's row factory, and now the writer is shown the repo's own setup code (`bookstore.db.connect`); and the spec audit could not check a call that needs a fixture (`reserve(conn, ...)`), so a bug-locking test passed, and now the probe is the flagged test itself with only the contradicting check swapped for the documented one.
- **Not yet verified:** a real GitHub App and OAuth app (they must be registered on github.com by the owner), webhooks delivered by GitHub.com (needs a public URL), and Java.

---

## 🗺 Roadmap
- [x] **Phase 0:** design, README, ADRs
- [x] **Phase 1: core CLI loop.** Repo analyzer, per-test baseline, unit test writer, local + Docker sandbox, gates, fixer loop, LangGraph resume
- [x] **Phase 2: proving test quality.** Mutation judge, risk prioritizer, failure classifier + bug reports, Hypothesis, set-cover dedupe
- [x] **Phase 3: RAG + graph context.** tree-sitter chunks, call graph, style matching, bug history, hybrid retrieval
- [x] **Phase 4: flaky test detective.** Shuffled runs, experiments for root cause, polluter bisection, at-risk tests, LLM explanations
- [x] **Phase 5: platform.** FastAPI, Postgres + Alembic, Redis + arq workers, Docker sandbox pool, auth and roles, run history
- [x] **Phase 6: GitHub + dashboard.** App/token auth, webhooks, PR bot, metric comments, Action, OAuth sign-in, React dashboard
- [x] **Phase 7: end-to-end testing.** Playwright explorer, role-based test writer, route-coverage gate, self-healing locators with approval
- [x] **Phase 8: evals + operations.** Known-bug benchmark, bug-locking metric, CI gate with replay, OpenTelemetry, Prometheus, deployment guide
- [x] **Phase 9a: integration-test writer.** Integration signals, real collaborators in context, platform-run databases (SQLite per test, PostgreSQL on a private network) instead of Testcontainers in the sandbox, faked HTTP ([ADR 0009](docs/adr/0009-integration-tests.md))
- [x] **Phase 9b, part 1: JS/TS track.** `testeng js`: tree-sitter analysis, Jest tests through the same gates, StrykerJS kill matrix, doc-comment bug reports, local + Docker sandboxes ([ADR 0010](docs/adr/0010-js-ts-track.md))
- [ ] **Phase 9b, part 2:** JS/TS runs in the platform (store, API, dashboard, PR bot), Vitest, ESM-only projects
- [ ] **Phase 9b, part 3 (stretch):** Java via Defects4J (needs a JDK; not started)

---

## ⚖ Responsible use
- Run it only on code you own or are allowed to test.
- Generated tests always go through review: a patch, `testeng apply`, or a PR on a new branch. Nothing is pushed to an existing branch.
- The free Gemini tier may use submitted data to improve Google's products. For private code, use local mode (`ollama` for every model). E2E sign-in credentials are sent to the model: use test accounts.
- Suspected bugs are reported with a reproducing test and a confidence score. They are leads for a person, not verdicts.

---

## 📝 Changelog
| Date | Change |
|---|---|
| 2026-12-09 | Project selected; README with architecture, pipeline, agents, stack, data model, API and roadmap |
| 2026-12-11 | Phases 1-2: hexagonal core, LangGraph pipeline with resume, per-test coverage, own mutation engine, gates with set-cover selection, failure triage and bug reports, LLM router with budget, local and Docker sandboxes, SQLAlchemy store, CLI |
| 2026-12-11 | Live eval recorded (6/6 detected, 0 false reports, 0 bug-locking); bug cases split out of multi-case tests; merged duplicate reports; parametrize-aware bug-locking removal; workspace paths stripped from tool output; full-platform live run |
| 2026-12-11 | Live Gemini verification; spec audit against bug-locking tests (found by the live run); pre-migration database adoption; CI `hashFiles` fix; Windows-safe BugsInPy extraction; Ollama adapter tests |
| 2026-12-11 | Docker sandbox verified end to end (warm containers); Phases 3-8: code RAG, flaky detective, platform (API, Postgres, arq, auth), GitHub + dashboard, Playwright E2E + healing, evals with bug-locking gate, observability; Compose stack verified live |
| 2026-12-19 | Review fixes: each git URL run gets its own fresh clone (no shared folder for same-name repos, no stale or racing checkouts); links pointing outside a repo are never followed; `runs.trigger`/`stage` widened for long user names on Postgres; revoking keys also ends JWT sessions; one run per PR head commit, atomically; run ids carry the year |
| 2026-12-19 | Phase 9a: integration-test writer (`--integration`, API `kind`, Action `tests` input). Finds functions that use a database, HTTP or other repo modules; gives tests a temp SQLite file or a fresh PostgreSQL database per test (run by the platform on an internal Docker network); HTTP faked with `monkeypatch`; `bookstore` sample with a planted bug; ADR 0009. Docker sandbox, Ollama and Playwright verified live; a failed local-model call (timeout, repeat loop, broken JSON) now goes to the hard model instead of pausing the run, and local output is capped at 8192 tokens |
| 2026-12-19 | Phase 9b part 1: JS/TS track (`testeng js`, Jest + StrykerJS, tree-sitter, `samples/jscart`, node-runner sandbox image, ADR 0010). Live checks: fully local Ollama run, real PR bot on GitHub.com, BugsInPy in Docker. Eval fix: the check against the fixed version runs in the run's own sandbox, and only real failures count as bug-locking. Git repo published to GitHub |
| 2026-12-19 | Fixes from the live integration runs: a failed local-model call goes to the hard model; a later round never imports a name twice; the integration writer is shown the repo's database setup code; the spec audit probes fixture-based calls with the flagged test's own setup (it found the `bookstore` bug live) |
