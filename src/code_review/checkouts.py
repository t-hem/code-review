"""A bare mirror per repository, and one worktree per review for the reviewer to read."""

import base64
import os
import pathlib
import subprocess


class Checkouts:
    def __init__(self, root: pathlib.Path, token, url="https://github.com/{repo}.git"):
        """`token` gives a GitHub token for a repository. It reaches git by environment only and is never stored."""
        self.root, self.token, self.url = root, token, url

    def fetch(self, repo: str) -> None:
        mirror = self._mirror(repo)
        if not mirror.exists():
            mirror.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q", "--bare", str(mirror)], check=True, capture_output=True)
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        if token := self.token(repo):
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            env |= {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
            }
        self._git(
            mirror,
            "fetch",
            "-q",
            "--prune",
            self.url.format(repo=repo),
            "+refs/heads/*:refs/heads/*",
            env=env,
        )

    def place(self, repo: str, review: int, sha: str) -> pathlib.Path:
        """The review's worktree, set to exactly this commit."""
        tree = self.root / "trees" / str(review)
        if tree.exists():
            self._git(tree, "checkout", "-q", "--force", "--detach", sha)
            self._git(tree, "clean", "-qfdx")
        else:
            tree.parent.mkdir(parents=True, exist_ok=True)
            self._git(self._mirror(repo), "worktree", "add", "-q", "--force", "--detach", str(tree), sha)
        return tree

    def desk(self, review: int) -> pathlib.Path:
        """An empty folder to start the reviewer in, so that it loads nothing from the code under review."""
        desk = self.root / "desks" / str(review)
        desk.mkdir(parents=True, exist_ok=True)
        return desk

    def tip(self, repo: str, branch: str) -> str:
        return self._git(self._mirror(repo), "rev-parse", f"refs/heads/{branch}").strip()

    def steps(self, repo: str, old: str, new: str) -> list[dict] | None:
        """What moved a branch from `old` to `new`, oldest first and a merge as one step. None if `old` is no longer
        part of it, so its history was rewritten."""
        mirror = self._mirror(repo)
        if self._git(mirror, "rev-list", "--max-count=1", old, f"^{new}").strip():
            return None
        out = self._git(
            mirror, "log", "--first-parent", "--reverse", "-z", "--format=%H%x1f%an%x1f%s", f"{old}..{new}"
        )
        return [
            dict(zip(("sha", "author", "subject"), e.split("\x1f"), strict=True))
            for e in out.split("\0")
            if e
        ]

    def overlap(self, repo: str, head: str, reviewed_base: str, base: str) -> set[str]:
        """Files the pull request touches that also changed on the base branch since it was reviewed."""
        mirror = self._mirror(repo)
        start = self._git(mirror, "merge-base", head, reviewed_base).strip()
        return self._names(mirror, start, head) & self._names(mirror, reviewed_base, base)

    def remove(self, repo: str, review: int) -> None:
        tree = self.root / "trees" / str(review)
        if tree.exists():
            self._git(self._mirror(repo), "worktree", "remove", "--force", str(tree))

    def _names(self, mirror: pathlib.Path, old: str, new: str) -> set[str]:
        return set(self._git(mirror, "diff", "--name-only", "--no-renames", "-z", old, new).split("\0")) - {
            ""
        }

    def _mirror(self, repo: str) -> pathlib.Path:
        return self.root / "mirrors" / (repo.replace("/", "__") + ".git")

    def _git(self, folder: pathlib.Path, *args: str, env: dict | None = None) -> str:
        command = ["git", "-c", "core.hooksPath=/dev/null", "-C", str(folder), *args]
        done = subprocess.run(command, check=False, capture_output=True, text=True, env=env, timeout=300)
        if done.returncode:
            raise RuntimeError(f"git {args[0]} failed: {done.stderr.strip()[:300]}")
        return done.stdout
