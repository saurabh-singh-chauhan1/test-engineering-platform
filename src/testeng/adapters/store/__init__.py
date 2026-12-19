"""Storage adapter: SQLAlchemy 2 over SQLite (local mode) or Postgres (platform mode).

The schema is owned by Alembic (`testeng/migrations`): opening a Store upgrades the database to the latest
revision, for SQLite and Postgres alike, so there is exactly one way the schema comes into being.
Tables follow the README's data model. Writes for a target are idempotent: saving a target's outcome first deletes
what an earlier (interrupted) attempt at the same target stored, so resumed runs never duplicate tests.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, String, Text, create_engine, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from ...domain.models import Target, UnitStatus

TEXT_FIELD = 128  # runs.trigger and runs.stage: they hold user names ("api:<name>", "approved by <name>")


def _now() -> datetime:
    return datetime.now(UTC)


def _clip(value, size: int = TEXT_FIELD):
    """Postgres rejects strings longer than the column (SQLite does not): never fail a write over a label."""
    return value[:size] if isinstance(value, str) else value


class DuplicateRun(Exception):
    """A run with the same dedupe key already exists."""

    def __init__(self, run_id: str):
        super().__init__(f"a run for this already exists: {run_id}")
        self.run_id = run_id


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[Any]: JSON, datetime: DateTime(timezone=True)}


class RepoRow(Base):
    __tablename__ = "repos"
    id: Mapped[int] = mapped_column(primary_key=True)
    location: Mapped[str] = mapped_column(String(1024), unique=True)  # local path or clone URL
    name: Mapped[str] = mapped_column(String(255))
    language: Mapped[str] = mapped_column(String(32), default="python")
    settings: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(default=_now)


class RunRow(Base):
    __tablename__ = "runs"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    repo_id: Mapped[int] = mapped_column(ForeignKey("repos.id"))
    commit_sha: Mapped[str] = mapped_column(String(64), default="")
    trigger: Mapped[str] = mapped_column(String(TEXT_FIELD), default="cli")
    scope: Mapped[dict[str, Any]] = mapped_column(default=dict)
    status: Mapped[str] = mapped_column(String(16), default="running")  # running | paused | done | failed
    stage: Mapped[str] = mapped_column(String(TEXT_FIELD), default="created")
    error: Mapped[str] = mapped_column(Text, default="")
    profile: Mapped[dict[str, Any]] = mapped_column(default=dict)
    llm: Mapped[dict[str, Any]] = mapped_column(default=dict)
    pr_url: Mapped[str] = mapped_column(String(512), default="")
    # Set for runs that must exist at most once (a GitHub PR head commit); the unique index makes that atomic.
    dedupe_key: Mapped[str | None] = mapped_column(String(128), default=None, unique=True, index=True)
    started_at: Mapped[datetime] = mapped_column(default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(default=None)


class TargetRow(Base):
    __tablename__ = "targets"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    key: Mapped[str] = mapped_column(String(512))
    file: Mapped[str] = mapped_column(String(512))
    symbol: Mapped[str] = mapped_column(String(255))
    risk: Mapped[float] = mapped_column(Float)
    reasons: Mapped[list[Any]] = mapped_column(default=list)
    coverage_before: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending | done
    metrics: Mapped[dict[str, Any]] = mapped_column(default=dict)
    test_path: Mapped[str] = mapped_column(String(512), default="")
    file_code: Mapped[str] = mapped_column(Text, default="")


class GeneratedTestRow(Base):
    __tablename__ = "generated_tests"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), index=True)
    target_key: Mapped[str] = mapped_column(String(512))
    name: Mapped[str] = mapped_column(String(255))
    path: Mapped[str] = mapped_column(String(512))
    code: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(Text, default="")
    gate_results: Mapped[list[Any]] = mapped_column(default=list)
    attempts: Mapped[int] = mapped_column(Integer, default=1)
    items: Mapped[list[Any]] = mapped_column(default=list)


class MutationRow(Base):
    __tablename__ = "mutation_results"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), index=True)
    target_key: Mapped[str] = mapped_column(String(512))
    mutant_id: Mapped[str] = mapped_column(String(255))
    line: Mapped[int] = mapped_column(Integer)
    operator: Mapped[str] = mapped_column(String(32))
    description: Mapped[str] = mapped_column(Text)
    before: Mapped[str] = mapped_column(String(16))
    after: Mapped[str] = mapped_column(String(16))


class BugRow(Base):
    __tablename__ = "suspected_bugs"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), index=True)
    target_key: Mapped[str] = mapped_column(String(512))
    unit: Mapped[str] = mapped_column(String(255))
    repro_code: Mapped[str] = mapped_column(Text)
    explanation: Mapped[str] = mapped_column(Text)
    spec_quote: Mapped[str] = mapped_column(Text)
    expected: Mapped[str] = mapped_column(Text)
    actual: Mapped[str] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float)
    failure: Mapped[str] = mapped_column(Text, default="")


class MetricsRow(Base):
    __tablename__ = "run_metrics"
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), primary_key=True)
    coverage_before: Mapped[float] = mapped_column(Float, default=0.0)
    coverage_after: Mapped[float] = mapped_column(Float, default=0.0)
    mutation_before: Mapped[float] = mapped_column(Float, default=0.0)
    mutation_after: Mapped[float] = mapped_column(Float, default=0.0)
    accepted: Mapped[int] = mapped_column(Integer, default=0)
    rejected: Mapped[int] = mapped_column(Integer, default=0)
    bugs: Mapped[int] = mapped_column(Integer, default=0)
    llm_calls: Mapped[int] = mapped_column(Integer, default=0)


class FlakyTestRow(Base):
    __tablename__ = "flaky_tests"
    id: Mapped[int] = mapped_column(primary_key=True)
    repo_id: Mapped[int] = mapped_column(ForeignKey("repos.id"), index=True)
    test_id: Mapped[str] = mapped_column(String(1024))
    flake_rate: Mapped[float] = mapped_column(Float)
    runs: Mapped[int] = mapped_column(Integer)
    failures: Mapped[int] = mapped_column(Integer)
    root_cause: Mapped[str] = mapped_column(String(32))
    polluter: Mapped[str] = mapped_column(String(1024), default="")
    evidence: Mapped[list[Any]] = mapped_column(default=list)
    explanation: Mapped[str] = mapped_column(Text, default="")
    fix: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="flaky")  # flaky | fixed (not flaky in the latest scan)
    first_seen: Mapped[datetime] = mapped_column(default=_now)
    last_seen: Mapped[datetime] = mapped_column(default=_now)


class UserRow(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True)
    role: Mapped[str] = mapped_column(String(16), default="viewer")  # viewer | maintainer | admin
    github_login: Mapped[str | None] = mapped_column(String(255), default=None, unique=True)
    created_at: Mapped[datetime] = mapped_column(default=_now)
    # JWTs issued before this time (epoch seconds) are refused: revoking a user's keys signs them out everywhere.
    tokens_after: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class ApiKeyRow(Base):
    __tablename__ = "api_keys"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    prefix: Mapped[str] = mapped_column(String(16), index=True)
    digest: Mapped[str] = mapped_column(String(64), unique=True)  # sha256 of the key; the key itself is never stored
    created_at: Mapped[datetime] = mapped_column(default=_now)
    last_used: Mapped[datetime | None] = mapped_column(default=None)
    revoked: Mapped[bool] = mapped_column(default=False)


class DeadLetterRow(Base):
    __tablename__ = "dead_letters"
    id: Mapped[int] = mapped_column(primary_key=True)
    job: Mapped[str] = mapped_column(String(64))
    args: Mapped[list[Any]] = mapped_column(default=list)
    error: Mapped[str] = mapped_column(Text)
    tries: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(default=_now)


ROLES = ("viewer", "maintainer", "admin")


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _row(obj) -> dict:
    return {c.key: getattr(obj, c.key) for c in obj.__table__.columns}


class Store:
    def __init__(self, url: str):
        if url.startswith("sqlite:///") and url != "sqlite:///:memory:":
            Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(url, future=True, pool_pre_ping=True)
        from ...migrations import upgrade

        upgrade(self.engine)
        self._session = sessionmaker(self.engine, expire_on_commit=False)

    def session(self) -> Session:
        return self._session()

    # ------------------------------------------------------------------ repos and runs
    def upsert_repo(self, location: str, name: str, language: str = "python") -> int:
        with self.session() as s, s.begin():
            row = s.scalar(select(RepoRow).where(RepoRow.location == location))
            if row is None:
                row = RepoRow(location=location, name=name, language=language)
                s.add(row)
                s.flush()
            return row.id

    def create_run(self, repo_id: int, *, commit: str, trigger: str, scope: dict,
                   dedupe_key: str | None = None) -> str:
        """`dedupe_key`: create the run only if no run has this key (atomic, through a unique index); otherwise
        raise DuplicateRun with the existing run's id."""
        run_id = f"r{datetime.now().strftime('%y%m%d-%H%M')}-{secrets.token_hex(3)}"
        try:
            with self.session() as s, s.begin():
                s.add(RunRow(id=run_id, repo_id=repo_id, commit_sha=commit, trigger=_clip(trigger), scope=scope,
                             dedupe_key=_clip(dedupe_key)))
        except IntegrityError:
            if dedupe_key is None:
                raise
            with self.session() as s:
                existing = s.scalar(select(RunRow.id).where(RunRow.dedupe_key == _clip(dedupe_key)))
            if existing is None:
                raise
            raise DuplicateRun(existing) from None
        return run_id

    def update_run(self, run_id: str, **fields) -> None:
        with self.session() as s, s.begin():
            row = s.get(RunRow, run_id)
            if row is None:
                raise KeyError(f"no run {run_id}")
            for k, v in fields.items():
                setattr(row, k, _clip(v) if k in ("stage", "trigger") else v)

    def get_run(self, run_id: str) -> dict:
        with self.session() as s:
            row = s.get(RunRow, run_id)
            if row is None:
                raise KeyError(f"no run '{run_id}' (see `testeng runs`)")
            out = _row(row)
            repo = s.get(RepoRow, row.repo_id)
            out["repo"] = _row(repo) if repo else {}
            return out

    def list_runs(self, limit: int = 20, repo_id: int | None = None) -> list[dict]:
        with self.session() as s:
            q = select(RunRow)
            if repo_id is not None:
                q = q.where(RunRow.repo_id == repo_id)
            rows = s.scalars(q.order_by(RunRow.started_at.desc()).limit(limit)).all()
            out = []
            for r in rows:
                d = _row(r)
                repo = s.get(RepoRow, r.repo_id)
                d["repo_name"] = repo.name if repo else "?"
                m = s.get(MetricsRow, r.id)
                d["metrics"] = _row(m) if m else None
                out.append(d)
            return out

    # ------------------------------------------------------------------ targets and outcomes
    def save_targets(self, run_id: str, targets: list[Target]) -> None:
        with self.session() as s, s.begin():
            s.execute(delete(TargetRow).where(TargetRow.run_id == run_id))
            for i, t in enumerate(targets):
                s.add(TargetRow(run_id=run_id, position=i, key=t.key, file=t.function.file,
                                symbol=t.function.qualname, risk=t.risk, reasons=t.reasons,
                                coverage_before=t.line_coverage))

    def targets(self, run_id: str) -> list[dict]:
        with self.session() as s:
            rows = s.scalars(select(TargetRow).where(TargetRow.run_id == run_id).order_by(TargetRow.position))
            return [_row(r) for r in rows]

    def save_outcome(self, run_id: str, outcome) -> None:
        """Store one target's TargetOutcome (replacing anything an interrupted attempt stored)."""
        key = outcome.target
        with self.session() as s, s.begin():
            for table in (GeneratedTestRow, BugRow, MutationRow):
                s.execute(delete(table).where(table.run_id == run_id, table.target_key == key))
            for u in outcome.units:
                r = u.report
                s.add(GeneratedTestRow(run_id=run_id, target_key=key, name=r.name, path=outcome.test_path,
                                       code=u.code, status=r.status.value, reason=r.reason,
                                       gate_results=[g.__dict__ for g in r.gates], attempts=r.attempts,
                                       items=u.items))
            for b in outcome.bugs:
                s.add(BugRow(run_id=run_id, target_key=key, unit=b.unit, repro_code=b.repro_code,
                             explanation=b.explanation, spec_quote=b.spec_quote, expected=b.expected,
                             actual=b.actual, confidence=b.confidence, failure=b.failure))
            for m in outcome.mutants:
                s.add(MutationRow(run_id=run_id, target_key=key, mutant_id=m["id"], line=m["line"],
                                  operator=m["operator"], description=m["description"], before=m["before"],
                                  after=m["after"]))
            row = s.scalar(select(TargetRow).where(TargetRow.run_id == run_id, TargetRow.key == key))
            if row is not None:
                row.status = "done"
                row.test_path = outcome.test_path
                row.file_code = outcome.file_code
                row.metrics = {k: getattr(outcome, k) for k in (
                    "mutants_total", "mutants_killed_before", "mutants_killed_after", "lines_total", "lines_before",
                    "lines_after", "branches_total", "branches_before", "branches_after")} | {
                    "equivalent": outcome.equivalent, "survivors": outcome.survivors, "notes": outcome.notes}

    def accepted_items(self, run_id: str) -> set[str]:
        with self.session() as s:
            rows = s.scalars(select(GeneratedTestRow.items).where(
                GeneratedTestRow.run_id == run_id, GeneratedTestRow.status == UnitStatus.ACCEPTED.value))
            return {i for items in rows for i in items}

    def tests(self, run_id: str, status: str | None = None) -> list[dict]:
        with self.session() as s:
            q = select(GeneratedTestRow).where(GeneratedTestRow.run_id == run_id)
            if status:
                q = q.where(GeneratedTestRow.status == status)
            return [_row(r) for r in s.scalars(q.order_by(GeneratedTestRow.id))]

    def reject_test(self, run_id: str, path: str, name: str, reason: str) -> None:
        with self.session() as s, s.begin():
            row = s.scalar(select(GeneratedTestRow).where(GeneratedTestRow.run_id == run_id,
                                                          GeneratedTestRow.path == path, GeneratedTestRow.name == name))
            if row is not None:
                row.status = UnitStatus.REJECTED.value
                row.reason = reason
                row.items = []

    def set_target_file(self, run_id: str, test_path: str, code: str) -> None:
        with self.session() as s, s.begin():
            for row in s.scalars(select(TargetRow).where(TargetRow.run_id == run_id, TargetRow.test_path == test_path)):
                row.file_code = code

    def bugs(self, run_id: str) -> list[dict]:
        with self.session() as s:
            return [_row(r) for r in s.scalars(select(BugRow).where(BugRow.run_id == run_id).order_by(BugRow.id))]

    def mutations(self, run_id: str) -> list[dict]:
        with self.session() as s:
            return [_row(r) for r in s.scalars(select(MutationRow).where(MutationRow.run_id == run_id)
                                                .order_by(MutationRow.id))]

    def save_metrics(self, run_id: str, **values) -> None:
        with self.session() as s, s.begin():
            row = s.get(MetricsRow, run_id) or MetricsRow(run_id=run_id)
            for k, v in values.items():
                setattr(row, k, v)
            s.merge(row)

    def metrics(self, run_id: str) -> dict | None:
        with self.session() as s:
            row = s.get(MetricsRow, run_id)
            return _row(row) if row else None

    # ------------------------------------------------------------------ flaky tests
    def save_flaky_scan(self, repo_id: int, findings, scanned_tests: set[str]) -> None:
        """Upsert findings (first_seen kept); flaky tests of earlier scans that now passed every run become 'fixed'."""
        now = _now()
        with self.session() as s, s.begin():
            existing = {r.test_id: r for r in s.scalars(select(FlakyTestRow).where(FlakyTestRow.repo_id == repo_id))}
            seen = set()
            for f in findings:
                row = existing.get(f.test_id) or FlakyTestRow(repo_id=repo_id, test_id=f.test_id, first_seen=now)
                row.flake_rate, row.runs, row.failures = f.flake_rate, f.runs, f.failures
                row.root_cause, row.polluter, row.evidence = f.root_cause.value, f.polluter or "", f.evidence
                row.explanation, row.fix, row.status, row.last_seen = f.explanation, f.fix, "flaky", now
                s.add(row)
                seen.add(f.test_id)
            for test_id, row in existing.items():
                if test_id not in seen and test_id in scanned_tests:
                    row.status = "fixed"

    def flaky_tests(self, repo_id: int) -> list[dict]:
        with self.session() as s:
            q = select(FlakyTestRow).where(FlakyTestRow.repo_id == repo_id).order_by(FlakyTestRow.flake_rate.desc())
            return [_row(r) for r in s.scalars(q)]

    def repos(self) -> list[dict]:
        with self.session() as s:
            return [_row(r) for r in s.scalars(select(RepoRow).order_by(RepoRow.id))]

    def repo(self, repo_id: int) -> dict:
        with self.session() as s:
            row = s.get(RepoRow, repo_id)
            if row is None:
                raise KeyError(f"no repo {repo_id}")
            return _row(row)

    def update_repo(self, repo_id: int, **fields) -> None:
        with self.session() as s, s.begin():
            row = s.get(RepoRow, repo_id)
            if row is None:
                raise KeyError(f"no repo {repo_id}")
            for k, v in fields.items():
                setattr(row, k, v)

    def trends(self, repo_id: int, limit: int = 50) -> list[dict]:
        """Finished runs of a repo, oldest first, with their metrics: the dashboard's trend lines."""
        with self.session() as s:
            q = (select(RunRow, MetricsRow).join(MetricsRow, MetricsRow.run_id == RunRow.id)
                 .where(RunRow.repo_id == repo_id, RunRow.status == "done")
                 .order_by(RunRow.started_at.desc()).limit(limit))
            out = [{"run_id": r.id, "started_at": r.started_at, "commit_sha": r.commit_sha, **_row(m)}
                   for r, m in s.execute(q)]
            return list(reversed(out))

    # ------------------------------------------------------------------ users and API keys
    def create_user(self, name: str, role: str = "viewer", github_login: str | None = None) -> int:
        if role not in ROLES:
            raise ValueError(f"role must be one of {', '.join(ROLES)}")
        with self.session() as s, s.begin():
            row = s.scalar(select(UserRow).where(UserRow.name == name))
            if row is None:
                row = UserRow(name=name, role=role, github_login=github_login)
                s.add(row)
                s.flush()
            else:
                row.role = role
            return row.id

    def user_by_github(self, login: str) -> dict | None:
        with self.session() as s:
            row = s.scalar(select(UserRow).where(UserRow.github_login == login))
            return _row(row) if row else None

    def user(self, user_id: int) -> dict | None:
        with self.session() as s:
            row = s.get(UserRow, user_id)
            return _row(row) if row else None

    def create_api_key(self, user_id: int) -> str:
        """Returns the key once; only its sha256 digest is stored."""
        key = "tek_" + secrets.token_urlsafe(32)
        with self.session() as s, s.begin():
            s.add(ApiKeyRow(user_id=user_id, prefix=key[:10], digest=_digest(key)))
        return key

    def authenticate_key(self, key: str) -> dict | None:
        with self.session() as s, s.begin():
            row = s.scalar(select(ApiKeyRow).where(ApiKeyRow.digest == _digest(key), ApiKeyRow.revoked.is_(False)))
            if row is None:
                return None
            row.last_used = _now()
            user = s.get(UserRow, row.user_id)
            return _row(user) if user else None

    def revoke_keys(self, user_id: int) -> int:
        """Revoke every API key of a user and sign them out: JWTs issued until now stop working too."""
        with self.session() as s, s.begin():
            rows = s.scalars(select(ApiKeyRow).where(ApiKeyRow.user_id == user_id, ApiKeyRow.revoked.is_(False)))
            n = 0
            for r in rows:
                r.revoked = True
                n += 1
            user = s.get(UserRow, user_id)
            if user is not None:
                # +1: JWT `iat` has whole seconds, so a token from this same second is refused as well
                user.tokens_after = int(time.time()) + 1
            return n

    # ------------------------------------------------------------------ dead letters
    def add_dead_letter(self, job: str, args: list, error: str, tries: int) -> None:
        with self.session() as s, s.begin():
            s.add(DeadLetterRow(job=job, args=list(args), error=error[-4000:], tries=tries))

    def dead_letters(self, limit: int = 50) -> list[dict]:
        with self.session() as s:
            q = select(DeadLetterRow).order_by(DeadLetterRow.id.desc()).limit(limit)
            return [_row(r) for r in s.scalars(q)]
