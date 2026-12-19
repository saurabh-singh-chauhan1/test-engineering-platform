"""Minimal GitHub REST client (httpx). Auth: a token (PAT / Actions GITHUB_TOKEN) or a GitHub App installation.

App auth: a short RS256 JWT signed with the App's private key is exchanged for an installation token (valid one
hour, cached until five minutes before expiry). Only the endpoints the PR bot needs are wrapped.
"""

from __future__ import annotations

import base64
import time
from datetime import datetime
from pathlib import Path

import httpx
import jwt

from ..config import Settings


class GitHubError(RuntimeError):
    pass


def app_jwt(app_id: str, private_key: str, now: float | None = None) -> str:
    now = int(now or time.time())
    return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": app_id}, private_key, algorithm="RS256")


class GitHubClient:
    def __init__(self, cfg: Settings, *, installation_id: int | None = None, transport: httpx.BaseTransport | None = None):
        self.cfg = cfg
        self.installation_id = installation_id
        self.http = httpx.Client(base_url=cfg.github_api, transport=transport, timeout=30,
                                 headers={"Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "testeng"})
        self._token: tuple[str, float] | None = None

    def _auth(self) -> dict[str, str]:
        if self.installation_id and self.cfg.github_app_id and self.cfg.github_private_key_path:
            if self._token is None or self._token[1] - 300 < time.time():
                key = Path(self.cfg.github_private_key_path).read_text(encoding="utf-8")
                r = self.http.post(f"/app/installations/{self.installation_id}/access_tokens",
                                   headers={"Authorization": f"Bearer {app_jwt(self.cfg.github_app_id, key)}"})
                self._check(r)
                data = r.json()
                expires = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")).timestamp()
                self._token = (data["token"], expires)
            return {"Authorization": f"token {self._token[0]}"}
        if self.cfg.github_token:
            return {"Authorization": f"Bearer {self.cfg.github_token}"}
        raise GitHubError("no GitHub credentials: set GITHUB_TOKEN, or GITHUB_APP_ID + GITHUB_PRIVATE_KEY_PATH")

    @staticmethod
    def _check(r: httpx.Response) -> None:
        if r.status_code >= 400:
            raise GitHubError(f"GitHub {r.request.method} {r.request.url.path}: {r.status_code} {r.text[:300]}")

    def _req(self, method: str, path: str, **kw) -> dict:
        r = self.http.request(method, path, headers=self._auth(), **kw)
        self._check(r)
        return r.json() if r.content else {}

    # ------------------------------------------------------------------ endpoints
    def repo(self, owner: str, name: str) -> dict:
        return self._req("GET", f"/repos/{owner}/{name}")

    def branch_sha(self, owner: str, name: str, branch: str) -> str:
        return self._req("GET", f"/repos/{owner}/{name}/git/ref/heads/{branch}")["object"]["sha"]

    def commit_files(self, owner: str, name: str, *, base_sha: str, branch: str, files: dict[str, str],
                     message: str) -> str:
        """One commit with all files on a new branch (Git Data API: blobs -> tree -> commit -> ref)."""
        base_tree = self._req("GET", f"/repos/{owner}/{name}/git/commits/{base_sha}")["tree"]["sha"]
        tree = []
        for path, content in sorted(files.items()):
            blob = self._req("POST", f"/repos/{owner}/{name}/git/blobs",
                             json={"content": base64.b64encode(content.encode()).decode(), "encoding": "base64"})
            tree.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        new_tree = self._req("POST", f"/repos/{owner}/{name}/git/trees", json={"base_tree": base_tree, "tree": tree})
        commit = self._req("POST", f"/repos/{owner}/{name}/git/commits",
                           json={"message": message, "tree": new_tree["sha"], "parents": [base_sha]})
        self._req("POST", f"/repos/{owner}/{name}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": commit["sha"]})
        return commit["sha"]

    def open_pull(self, owner: str, name: str, *, head: str, base: str, title: str, body: str) -> dict:
        return self._req("POST", f"/repos/{owner}/{name}/pulls",
                         json={"title": title, "head": head, "base": base, "body": body, "draft": False})

    def comment(self, owner: str, name: str, number: int, body: str) -> dict:
        return self._req("POST", f"/repos/{owner}/{name}/issues/{number}/comments", json={"body": body})
