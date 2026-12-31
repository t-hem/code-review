"""GitHub as the Code Review App: read pull requests, publish the check, comment and merge."""

import time
from datetime import datetime

import httpx
import jwt

CHECK = "code-review"
PASSED = ("success", "neutral", "skipped")


class NotMergeable(Exception):
    """GitHub refused: the head moved, there is a conflict, or a rule isn't met. Nothing was merged."""


class GitHub:
    def __init__(self, app_id: str, private_key: str, transport=None):
        self.app_id, self._key = app_id, private_key
        self._login: str | None = None
        self._tokens: dict[str, tuple[str, float]] = {}
        self.http = httpx.Client(
            base_url="https://api.github.com",
            headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
            timeout=30,
            transport=transport,
        )

    def login(self) -> str:
        """The account the App acts as."""
        if self._login is None:
            headers = {"Authorization": f"Bearer {self._app_token()}"}
            self._login = self.http.get("/app", headers=headers).raise_for_status().json()["slug"] + "[bot]"
        return self._login

    def pulls(self, repo: str) -> list[dict]:
        """Every open pull request."""
        return self._pages(repo, "/pulls?state=open")

    def pull(self, repo: str, number: int) -> dict:
        return self._call(repo, "GET", f"/pulls/{number}").json()

    def deletes_branches(self, repo: str) -> bool:
        """Whether GitHub deletes the branch of a merged pull request."""
        return bool(self._call(repo, "GET", "").json().get("delete_branch_on_merge"))

    def open_pull(self, repo: str, branch: str, base: str, title: str, body: str) -> dict:
        request = {"head": branch, "base": base, "title": title, "body": body}
        return self._call(repo, "POST", "/pulls", json=request).json()

    def start_check(self, repo: str, sha: str) -> int:
        body = {"name": CHECK, "head_sha": sha, "status": "in_progress"}
        return self._call(repo, "POST", "/check-runs", json=body).json()["id"]

    def finish_check(self, repo: str, check: int, passed: bool | None, title: str, summary: str) -> None:
        """A review that failed to run is not a pass, so it is finished with passed=False. None cancels the check."""
        body = {
            "status": "completed",
            "conclusion": {True: "success", False: "failure", None: "cancelled"}[passed],
            "output": {"title": title, "summary": summary[:65000]},
        }
        self._call(repo, "PATCH", f"/check-runs/{check}", json=body)

    def comment(self, repo: str, number: int, body: str) -> int:
        return self._call(repo, "POST", f"/issues/{number}/comments", json={"body": body}).json()["id"]

    def find_comment(self, repo: str, number: int, marker: str) -> int | None:
        """Our own comment with this marker. Anyone can write the marker, so the App must be the author."""
        for item in self._pages(repo, f"/issues/{number}/comments"):
            app = item.get("performed_via_github_app") or {}
            if str(app.get("id")) == self.app_id and marker in item["body"]:
                return item["id"]
        return None

    def others_pass(self, repo: str, sha: str) -> bool:
        """Whether every check besides ours has passed. A commit without other checks passes."""
        for run in self._pages(repo, f"/commits/{sha}/check-runs?filter=latest", "check_runs"):
            ours = run["name"] == CHECK and str((run.get("app") or {}).get("id")) == self.app_id
            if not ours and run.get("conclusion") not in PASSED:
                return False
        status = self._call(repo, "GET", f"/commits/{sha}/status").json()
        return status["total_count"] == 0 or status["state"] == "success"

    def merge(self, repo: str, number: int, sha: str) -> str:
        """Merge exactly this head and return the merge commit. GitHub refuses if the branch has moved."""
        response = self._call(
            repo,
            "PUT",
            f"/pulls/{number}/merge",
            json={"sha": sha, "merge_method": "merge"},
            allow=(405, 409, 422),
        )
        if response.status_code != 200:
            raise NotMergeable(response.json().get("message", "GitHub refused the merge"))
        return response.json()["sha"]

    def merged_by_us(self, repo: str, sha: str) -> bool:
        """Whether this commit is the merge of a pull request that the App itself merged."""
        for found in self._pages(repo, f"/commits/{sha}/pulls"):
            if found.get("merge_commit_sha") == sha:
                pull = self.pull(repo, found["number"])
                if pull.get("merged") and (pull.get("merged_by") or {}).get("login") == self.login():
                    return True
        return False

    def _pages(self, repo: str, path: str, field: str | None = None) -> list[dict]:
        items, page = [], 1
        joiner = "&" if "?" in path else "?"
        while True:
            data = self._call(repo, "GET", f"{path}{joiner}per_page=100&page={page}").json()
            batch = data[field] if field else data
            items += batch
            if len(batch) < 100:
                return items
            page += 1

    def _call(self, repo: str, method: str, path: str, allow: tuple = (), **options) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.token(repo)}"}
        response = self.http.request(method, f"/repos/{repo}{path}", headers=headers, **options)
        if response.status_code == 401:
            self._tokens.pop(repo, None)
        if response.status_code not in allow:
            response.raise_for_status()
        return response

    def _app_token(self) -> str:
        now = int(time.time())
        claims = {"iss": self.app_id, "iat": now - 60, "exp": now + 540}
        return jwt.encode(claims, self._key, algorithm="RS256")

    def token(self, repo: str) -> str:
        """A token for this one repository, good for an hour."""
        token, expires = self._tokens.get(repo, ("", 0))
        if expires - time.time() > 300:
            return token
        headers = {"Authorization": f"Bearer {self._app_token()}"}
        found = self.http.get(f"/repos/{repo}/installation", headers=headers).raise_for_status().json()
        answer = self.http.post(
            f"/app/installations/{found['id']}/access_tokens",
            headers=headers,
            json={"repositories": [repo.split("/")[1]]},
        )
        data = answer.raise_for_status().json()
        self._tokens[repo] = data["token"], datetime.fromisoformat(data["expires_at"]).timestamp()
        return data["token"]
