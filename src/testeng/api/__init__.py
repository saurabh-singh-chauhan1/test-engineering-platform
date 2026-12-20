"""REST API (FastAPI). OpenAPI docs at /docs.

Auth: `Authorization: Bearer <token>` where the token is an API key (`tek_...`, made with `testeng admin
create-key`) or a JWT from `POST /auth/token` / GitHub login. Roles: viewer (read), maintainer (start runs,
approve, scan), admin (users). `TESTENG_AUTH=0` turns auth off for single-user local use.
"""

# No `from __future__ import annotations` here: FastAPI must evaluate the Annotated dependency aliases defined
# inside create_app at decoration time.
import hashlib
import hmac
import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import __version__
from ..config import Settings
from ..jobs import JobQueue, make_queue
from ..observability import setup_tracing, span

log = logging.getLogger(__name__)
ROLE_RANK = {"viewer": 0, "maintainer": 1, "admin": 2}
DASHBOARD = Path(__file__).resolve().parents[3] / "dashboard" / "dist"


class RepoIn(BaseModel):
    location: str = Field(description="Local folder visible to the workers, or an https:// git URL")
    github: dict | None = Field(default=None, description='{"owner": ..., "repo": ..., "installation_id": ...}')


class RunIn(BaseModel):
    kind: Literal["unit", "integration"] = Field(
        default="unit", description="integration: functions that use a database, HTTP or other repo modules")
    top: int | None = Field(default=None, ge=1, le=200)
    changed_since: str | None = None
    targets: list[str] = Field(default_factory=list)
    ref: str | None = None


class FlakyIn(BaseModel):
    runs: int = Field(default=10, ge=2, le=200)


class TokenIn(BaseModel):
    api_key: str


def create_app(cfg: Settings | None = None, *, platform=None, queue: JobQueue | None = None,
               http_transport=None) -> FastAPI:
    from ..service import Platform

    cfg = cfg or Settings()
    setup_tracing("testeng-api")
    platform = platform or Platform(cfg)
    store = platform.store
    queue = queue or make_queue(cfg, lambda: Platform(cfg, store=store))
    if cfg.secret and len(cfg.secret.encode()) < 32:
        raise ValueError("TESTENG_SECRET must be at least 32 bytes (HS256); generate one with "
                         "`python -c \"import secrets; print(secrets.token_urlsafe(48))\"`")
    secret = cfg.secret or secrets.token_urlsafe(32)
    if not cfg.secret and cfg.auth:
        log.warning("TESTENG_SECRET is not set: JWTs will not survive a restart (API keys still work).")

    app = FastAPI(title="Test Engineering Platform", version=__version__,
                  description="Generates tests that are proven useful: they pass reliably, add coverage and catch "
                              "injected bugs.")
    app.add_middleware(CORSMiddleware, allow_origins=[o.strip() for o in cfg.cors_origins.split(",") if o.strip()],
                       allow_methods=["*"], allow_headers=["*"])
    app.state.platform, app.state.queue, app.state.cfg = platform, queue, cfg

    # ------------------------------------------------------------------ auth
    def issue_jwt(user: dict, hours: int = 12) -> str:
        now = datetime.now(UTC)
        return jwt.encode({"sub": str(user["id"]), "name": user["name"], "role": user["role"], "iat": now,
                           "exp": now + timedelta(hours=hours)}, secret, algorithm="HS256")

    app.state.issue_jwt = issue_jwt

    def current_user(authorization: Annotated[str | None, Header()] = None) -> dict:
        if not cfg.auth:
            return {"id": 0, "name": "local", "role": "admin"}
        if not authorization or not authorization.lower().startswith("bearer "):
            if cfg.public_viewer:  # public demo: read-only guest
                return {"id": -1, "name": "guest", "role": "viewer"}
            raise HTTPException(401, "missing bearer token", headers={"WWW-Authenticate": "Bearer"})
        token = authorization.split(" ", 1)[1].strip()
        if token.startswith("tek_"):
            user = store.authenticate_key(token)
        else:
            try:
                claims = jwt.decode(token, secret, algorithms=["HS256"], options={"require": ["sub", "iat", "exp"]})
            except jwt.PyJWTError:
                raise HTTPException(401, "invalid or expired token") from None
            user = store.user(int(claims["sub"]))
            if user is not None and int(claims["iat"]) < (user.get("tokens_after") or 0):
                raise HTTPException(401, "token was revoked: sign in again")
        if user is None:
            raise HTTPException(401, "unknown or revoked credentials")
        return user

    def require(role: str):
        def dep(user: Annotated[dict, Depends(current_user)]) -> dict:
            if ROLE_RANK.get(user["role"], -1) < ROLE_RANK[role]:
                raise HTTPException(403, f"needs the {role} role")
            return user
        return dep

    Viewer = Annotated[dict, Depends(require("viewer"))]
    Maintainer = Annotated[dict, Depends(require("maintainer"))]

    def _run_or_404(run_id: str) -> dict:
        try:
            return store.get_run(run_id)
        except KeyError:
            raise HTTPException(404, f"no run {run_id}") from None

    def _repo_or_404(repo_id: int) -> dict:
        try:
            return store.repo(repo_id)
        except KeyError:
            raise HTTPException(404, f"no repo {repo_id}") from None

    # ------------------------------------------------------------------ routes
    @app.get("/health")
    def health() -> dict:
        from sqlalchemy import text

        with store.engine.connect() as c:
            c.execute(text("SELECT 1"))
        return {"status": "ok", "queue": cfg.queue, "sandbox": cfg.sandbox}

    @app.post("/auth/token")
    def token(body: TokenIn) -> dict:
        user = store.authenticate_key(body.api_key)
        if user is None:
            raise HTTPException(401, "invalid API key")
        return {"access_token": issue_jwt(user), "token_type": "bearer", "user": user}

    @app.get("/auth/github/login", include_in_schema=False)
    def github_login() -> RedirectResponse:
        """Dashboard sign-in with GitHub (OAuth app: GITHUB_CLIENT_ID / GITHUB_CLIENT_SECRET)."""
        if not cfg.github_client_id:
            raise HTTPException(404, "GitHub sign-in is not configured")
        state = jwt.encode({"nonce": secrets.token_urlsafe(16), "exp": datetime.now(UTC) + timedelta(minutes=10)},
                           secret, algorithm="HS256")
        query = urlencode({"client_id": cfg.github_client_id, "state": state, "scope": "read:user",
                           "redirect_uri": f"{cfg.public_url}/auth/github/callback"})
        return RedirectResponse(f"{cfg.github_web}/login/oauth/authorize?{query}")

    @app.get("/auth/github/callback", include_in_schema=False)
    def github_callback(code: str, state: str) -> RedirectResponse:
        try:
            jwt.decode(state, secret, algorithms=["HS256"])
        except jwt.PyJWTError:
            raise HTTPException(400, "invalid or expired sign-in state") from None
        with httpx.Client(transport=http_transport, timeout=20) as http:
            tok = http.post(f"{cfg.github_web}/login/oauth/access_token", headers={"Accept": "application/json"},
                            data={"client_id": cfg.github_client_id, "client_secret": cfg.github_client_secret,
                                  "code": code}).json().get("access_token")
            if not tok:
                raise HTTPException(401, "GitHub did not return an access token")
            login = http.get(f"{cfg.github_api}/user", headers={"Authorization": f"Bearer {tok}"}).json()["login"]
        user = store.user_by_github(login)
        if user is None:
            raise HTTPException(403, f"{login} has no account here: an admin can run "
                                     f"`testeng admin create-user <name> --github {login}`")
        return RedirectResponse(f"/#token={issue_jwt(user)}")

    @app.get("/me")
    def me(user: Viewer) -> dict:
        return user

    @app.get("/repos")
    def repos(_: Viewer) -> list[dict]:
        out = []
        for r in store.repos():
            runs = store.list_runs(limit=1, repo_id=r["id"])
            out.append(r | {"last_run": runs[0] if runs else None,
                            "flaky": sum(1 for f in store.flaky_tests(r["id"]) if f["status"] == "flaky")})
        return out

    @app.post("/repos", status_code=201)
    def add_repo(body: RepoIn, _: Maintainer) -> dict:
        try:
            repo_id = platform.register_repo(body.location)
        except FileNotFoundError as e:
            raise HTTPException(422, str(e)) from None
        if body.github:
            store.update_repo(repo_id, settings=store.repo(repo_id)["settings"] | {"github": body.github})
        return store.repo(repo_id)

    @app.get("/repos/{repo_id}")
    def get_repo(repo_id: int, _: Viewer) -> dict:
        return _repo_or_404(repo_id)

    @app.post("/repos/{repo_id}/runs", status_code=202)
    async def start_run(repo_id: int, body: RunIn, user: Maintainer) -> dict:
        repo = _repo_or_404(repo_id)
        run_id = platform.start_run(repo["location"], top=body.top, changed_since=body.changed_since,
                                    only=body.targets or None, trigger=f"api:{user['name']}", ref=body.ref,
                                    kind=body.kind)
        await queue.enqueue("run_pipeline", run_id, job_id=f"run:{run_id}")
        return store.get_run(run_id)

    @app.get("/repos/{repo_id}/trends")
    def trends(repo_id: int, _: Viewer) -> list[dict]:
        _repo_or_404(repo_id)
        return store.trends(repo_id)

    @app.get("/repos/{repo_id}/flaky")
    def flaky(repo_id: int, _: Viewer) -> list[dict]:
        _repo_or_404(repo_id)
        return store.flaky_tests(repo_id)

    @app.post("/repos/{repo_id}/flaky", status_code=202)
    async def flaky_scan(repo_id: int, body: FlakyIn, _: Maintainer) -> dict:
        _repo_or_404(repo_id)
        queued = await queue.enqueue("flaky_scan", repo_id, body.runs, job_id=f"flaky:{repo_id}")
        return {"queued": queued}

    @app.get("/runs")
    def runs(_: Viewer, repo_id: int | None = None, limit: int = 50) -> list[dict]:
        return store.list_runs(limit=min(limit, 500), repo_id=repo_id)

    @app.get("/runs/{run_id}")
    def get_run(run_id: str, _: Viewer) -> dict:
        run = _run_or_404(run_id)
        return run | {"metrics": store.metrics(run_id)}

    @app.get("/runs/{run_id}/targets")
    def targets(run_id: str, _: Viewer) -> list[dict]:
        _run_or_404(run_id)
        return store.targets(run_id)

    @app.get("/runs/{run_id}/tests")
    def tests(run_id: str, _: Viewer, status: str | None = None) -> list[dict]:
        _run_or_404(run_id)
        return store.tests(run_id, status)

    @app.get("/runs/{run_id}/bugs")
    def bugs(run_id: str, _: Viewer) -> list[dict]:
        _run_or_404(run_id)
        return store.bugs(run_id)

    @app.get("/runs/{run_id}/mutants")
    def mutants(run_id: str, _: Viewer) -> list[dict]:
        _run_or_404(run_id)
        return store.mutations(run_id)

    def _run_file(run_id: str, name: str) -> Path:
        _run_or_404(run_id)
        path = platform.run_dir(run_id) / name
        if not path.exists():
            raise HTTPException(404, f"{name} is not ready yet")
        return path

    @app.get("/runs/{run_id}/report", response_class=PlainTextResponse)
    def report(run_id: str, _: Viewer) -> str:
        return _run_file(run_id, "report.md").read_text(encoding="utf-8")

    @app.get("/runs/{run_id}/patch", response_class=PlainTextResponse)
    def patch(run_id: str, _: Viewer) -> str:
        return _run_file(run_id, "patch.diff").read_text(encoding="utf-8")

    @app.get("/runs/{run_id}/events")
    def events(run_id: str, _: Viewer, since: int = 0) -> dict:
        _run_or_404(run_id)
        path = platform.run_dir(run_id) / "events.log"
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return {"lines": lines[since:], "next": len(lines)}

    @app.post("/runs/{run_id}/resume", status_code=202)
    async def resume(run_id: str, _: Maintainer) -> dict:
        run = _run_or_404(run_id)
        if run["status"] == "done":
            raise HTTPException(409, "run is already done")
        queued = await queue.enqueue("resume_run", run_id, job_id=f"resume:{run_id}")
        return {"queued": queued}

    @app.post("/runs/{run_id}/approve", status_code=202)
    async def approve(run_id: str, user: Maintainer) -> dict:
        run = _run_or_404(run_id)
        if run["status"] != "done":
            raise HTTPException(409, f"run is {run['status']}, not done")
        if not (run.get("repo", {}).get("settings") or {}).get("github"):
            raise HTTPException(409, "this repo has no GitHub integration: download /runs/{id}/patch and apply it")
        queued = await queue.enqueue("open_pr", run_id, job_id=f"pr:{run_id}")
        store.update_run(run_id, stage=f"approved by {user['name']}")
        return {"queued": queued}

    @app.post("/webhooks/github", status_code=202)
    async def github_webhook(request: Request,
                             x_hub_signature_256: Annotated[str | None, Header()] = None,
                             x_github_event: Annotated[str | None, Header()] = None) -> dict:
        body = await request.body()
        from ..github.webhooks import handle_event, verify_signature

        if not verify_signature(cfg.github_webhook_secret, body, x_hub_signature_256 or ""):
            raise HTTPException(401, "bad signature")
        return await handle_event(platform, queue, x_github_event or "", json.loads(body or b"{}"))

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> PlainTextResponse:
        """Prometheus: fleet-wide numbers from the database (correct with any number of API/worker processes),
        plus this process's counters."""
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
        from sqlalchemy import func, select

        from ..adapters.store import DeadLetterRow, FlakyTestRow, GeneratedTestRow, MetricsRow, RunRow

        lines = []
        with store.session() as s:
            lines.append("# TYPE testeng_runs gauge")
            for status, n in s.execute(select(RunRow.status, func.count()).group_by(RunRow.status)):
                lines.append(f'testeng_runs{{status="{status}"}} {n}')
            lines.append("# TYPE testeng_generated_tests gauge")
            for status, n in s.execute(select(GeneratedTestRow.status, func.count()).group_by(GeneratedTestRow.status)):
                lines.append(f'testeng_generated_tests{{status="{status}"}} {n}')
            flaky = s.scalar(select(func.count()).select_from(FlakyTestRow).where(FlakyTestRow.status == "flaky"))
            dead = s.scalar(select(func.count()).select_from(DeadLetterRow))
            calls = s.scalar(select(func.coalesce(func.sum(MetricsRow.llm_calls), 0)))
            accepted = s.scalar(select(func.coalesce(func.sum(MetricsRow.accepted), 0)))
        lines += ["# TYPE testeng_flaky_tests gauge", f"testeng_flaky_tests {flaky}",
                  "# TYPE testeng_dead_letters gauge", f"testeng_dead_letters {dead}",
                  "# TYPE testeng_cloud_calls_per_accepted_test gauge",
                  f"testeng_cloud_calls_per_accepted_test {calls / accepted if accepted else 0:.4f}"]
        body = "\n".join(lines) + "\n" + generate_latest().decode()
        return PlainTextResponse(body, media_type=CONTENT_TYPE_LATEST)

    @app.middleware("http")
    async def trace_requests(request: Request, call_next):
        with span(f"http {request.method}", **{"http.method": request.method, "http.target": request.url.path}) as sp:
            response = await call_next(request)
            sp.set_attribute("http.status_code", response.status_code)
            return response

    if DASHBOARD.exists():
        app.mount("/assets", StaticFiles(directory=DASHBOARD / "assets"), name="assets")

        @app.get("/", include_in_schema=False)
        def dashboard_index() -> FileResponse:
            return FileResponse(DASHBOARD / "index.html")

    return app


def sign(secret: str, body: bytes) -> str:
    """GitHub-style HMAC signature (used by tests and the webhook verifier)."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
