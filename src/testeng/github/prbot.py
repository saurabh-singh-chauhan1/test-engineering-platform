"""PR Bot: open a pull request with a run's accepted tests, and comment metric deltas on pull requests.

Nothing is ever pushed to an existing branch: accepted tests go to a new `testeng/<run-id>` branch and a pull request
that a person reviews and merges.
"""

from __future__ import annotations

from ..config import Settings
from .client import GitHubClient


def _target(platform, run: dict) -> tuple[str, str, int | None]:
    gh = (run.get("repo", {}).get("settings") or {}).get("github") or {}
    if not gh.get("owner") or not gh.get("repo"):
        raise ValueError("repo has no GitHub settings (owner, repo)")
    return gh["owner"], gh["repo"], gh.get("installation_id")


def summary_markdown(platform, run_id: str) -> str:
    m = platform.store.metrics(run_id) or {}
    bugs = platform.store.bugs(run_id)
    lines = [f"### 🧪 Test engineering run `{run_id}`", "",
             "| | Before | After |", "|---|---|---|",
             f"| Coverage (lines + branches) | {m.get('coverage_before', 0):.1f}% | {m.get('coverage_after', 0):.1f}% |",
             f"| Mutation score (targeted functions) | {m.get('mutation_before', 0):.0%} | {m.get('mutation_after', 0):.0%} |",
             "", f"**{m.get('accepted', 0)} tests accepted** (each passed 5 shuffled runs and adds coverage or kills "
                 f"mutants), {m.get('rejected', 0)} rejected."]
    if bugs:
        lines += ["", f"**{len(bugs)} suspected bug(s)** (leads to check, each with a reproducing test):"]
        lines += [f"- `{b['target_key'].split('::')[-1]}`: {b['explanation'][:200]} (spec: \"{b['spec_quote'][:120]}\")"
                  for b in bugs]
    return "\n".join(lines)


def open_pull_request(platform, run_id: str, *, client: GitHubClient | None = None) -> str:
    run = platform.store.get_run(run_id)
    owner, name, installation = _target(platform, run)
    acc = platform.run_dir(run_id) / "accepted"
    files = {p.relative_to(acc).as_posix(): p.read_text(encoding="utf-8") for p in sorted(acc.rglob("*.py"))} \
        if acc.exists() else {}
    if not files:
        raise ValueError(f"run {run_id} has no accepted tests to propose")
    gh = client or GitHubClient(platform.cfg if isinstance(platform.cfg, Settings) else Settings(),
                                installation_id=installation)
    info = gh.repo(owner, name)
    base = run["scope"].get("pr_head_ref") or info["default_branch"]
    base_sha = gh.branch_sha(owner, name, base)
    branch = f"testeng/{run_id}"
    gh.commit_files(owner, name, base_sha=base_sha, branch=branch, files=files,
                    message=f"Add {len(files)} generated test file(s) from testeng run {run_id}")
    pr = gh.open_pull(owner, name, head=branch, base=base, title=f"Add tests from test engineering run {run_id}",
                      body=summary_markdown(platform, run_id) + "\n\nGenerated tests: please review before merging.")
    platform.store.update_run(run_id, pr_url=pr["html_url"])
    return pr["html_url"]


def comment_on_pull(platform, run_id: str, *, client: GitHubClient | None = None) -> None:
    run = platform.store.get_run(run_id)
    number = run["scope"].get("pr_number")
    if not number:
        return
    owner, name, installation = _target(platform, run)
    gh = client or GitHubClient(platform.cfg, installation_id=installation)
    gh.comment(owner, name, int(number), summary_markdown(platform, run_id)
               + "\n\nA maintainer can open a PR with these tests from the dashboard (Approve).")
