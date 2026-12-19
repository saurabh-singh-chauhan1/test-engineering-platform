"""GitHub webhooks: HMAC-verified, idempotent.

- `pull_request` (opened / synchronize / reopened) on a registered repo: start a run limited to the functions the
  PR changed, at the PR's head commit. GitHub redelivers webhooks, so a run already started for the same head
  commit is not started twice.
- `ping`: acknowledged.
"""

from __future__ import annotations

import hashlib
import hmac


def verify_signature(secret: str, body: bytes, signature: str) -> bool:
    if not secret:
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature or "")


def _find_repo(store, owner: str, name: str) -> dict | None:
    for r in store.repos():
        gh = (r.get("settings") or {}).get("github") or {}
        if gh.get("owner", "").lower() == owner.lower() and gh.get("repo", "").lower() == name.lower():
            return r
    return None


async def handle_event(platform, queue, event: str, payload: dict) -> dict:
    if event == "ping":
        return {"ok": True}
    if event != "pull_request" or payload.get("action") not in ("opened", "synchronize", "reopened"):
        return {"ignored": event}
    pr = payload["pull_request"]
    owner, name = payload["repository"]["owner"]["login"], payload["repository"]["name"]
    repo = _find_repo(platform.store, owner, name)
    if repo is None:
        return {"ignored": f"{owner}/{name} is not registered"}
    head_sha = pr["head"]["sha"]
    for run in platform.store.list_runs(limit=200, repo_id=repo["id"]):
        if run["scope"].get("head_sha") == head_sha:
            return {"duplicate": run["id"]}
    installation = (payload.get("installation") or {}).get("id")
    if installation:
        gh = repo["settings"].get("github", {})
        if gh.get("installation_id") != installation:
            platform.store.update_repo(repo["id"], settings=repo["settings"] | {"github": gh | {
                "installation_id": installation}})
    from ..adapters.store import DuplicateRun

    try:
        # The scan above is a fast path; the dedupe key makes "one run per head commit" atomic when two deliveries
        # of the same event arrive at once (several API processes).
        run_id = platform.start_run(repo["location"], changed_since=pr["base"]["sha"],
                                    trigger=f"github:pr#{pr['number']}", ref=f"pull/{pr['number']}/head",
                                    scope_extra={"pr_number": pr["number"], "head_sha": head_sha,
                                                 "pr_head_ref": pr["head"]["ref"]},
                                    dedupe_key=f"{repo['id']}:pr:{head_sha}")
    except DuplicateRun as e:
        return {"duplicate": e.run_id}
    await queue.enqueue("run_pipeline", run_id, job_id=f"run:{run_id}")
    return {"run": run_id}
