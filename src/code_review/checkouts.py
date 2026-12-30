"""A bare mirror per repository, and a clone of its own for every reviewer."""

import base64
import logging
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading

log = logging.getLogger(__name__)

READ_LIMIT = 5_000_000  # bytes


class Checkouts:
    def __init__(self, root: pathlib.Path, token, url="https://github.com/{repo}.git"):
        """`token` gives a GitHub token for a repository. It reaches git by environment only and is never stored."""
        self.root, self.token, self.url = root, token, url

    def fetch(self, repo: str) -> None:
        mirror = self._mirror(repo)
        if not mirror.exists():
            mirror.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q", "--bare", str(mirror)], check=True, capture_output=True)
        self._fetch(repo, "--prune", "+refs/heads/*:refs/heads/*")

    def fetch_pull(self, repo: str, number: int, sha: str) -> bool:
        """Get a pull request that may come from a fork. False if GitHub doesn't serve this commit yet."""
        if not self._has(repo, sha):
            self._fetch(repo, f"+refs/pull/{number}/head:refs/pull/{number}/head")
        return self._has(repo, sha)

    def _has(self, repo: str, sha: str) -> bool:
        try:
            self._git(self._mirror(repo), "cat-file", "-e", f"{sha}^{{commit}}")
        except RuntimeError:
            return False
        return True

    def _fetch(self, repo: str, *what: str) -> None:
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        if token := self.token(repo):
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            env |= {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
            }
        options = [w for w in what if w.startswith("--")]
        refs = [w for w in what if not w.startswith("--")]
        self._git(
            self._mirror(repo),
            "fetch",
            "-q",
            "--no-tags",
            *options,
            self.url.format(repo=repo),
            *refs,
            env=env,
        )

    def place(self, repo: str, review: int, sha: str, beside: tuple[str, ...] = ()) -> pathlib.Path:
        """A new clone at exactly this commit, in the reviewer's folder. `beside` names local repositories whose
        committed state the project needs next to it.

        The reviewer can change everything in that folder, git's own files included, and git runs what such files say.
        So git never runs in there from here: every clone is made elsewhere and moved in, and the old one moved out."""
        made = self._aside(review)
        self._clone(self._mirror(repo), made / "code", sha)
        for path in beside:
            source = pathlib.Path(path)
            self._clone(source, made / source.name, self._git(source, "rev-parse", "HEAD").strip())
        desk, old = self.desk(review), self._aside(review)
        for new in made.iterdir():
            if os.path.lexists(desk / new.name):
                os.rename(desk / new.name, old / new.name)
            os.rename(new, desk / new.name)
        made.rmdir()
        shutil.rmtree(old, ignore_errors=True)  # what is left goes when the review ends
        return desk / "code"

    def _clone(self, source: pathlib.Path, target: pathlib.Path, sha: str) -> None:
        """A copy that shares no files with its source and has no remote."""
        target.mkdir()
        self._git(target, "init", "-q", "--template=")
        self._git(target, "fetch", "-q", "--no-tags", str(source), sha, "+refs/heads/*:refs/remotes/origin/*")
        self._git(target, "checkout", "-q", "--detach", sha)

    def _aside(self, review: int) -> pathlib.Path:
        """A new empty folder that no reviewer is given. Only the sandbox keeps one from looking for it."""
        folder = self.root / "aside" / str(review)
        folder.mkdir(parents=True, exist_ok=True)
        return pathlib.Path(tempfile.mkdtemp(dir=folder))

    def desk(self, review: int) -> pathlib.Path:
        """The reviewer's own folder. It starts there and not in the code, so that it loads nothing from it."""
        desk = self.root / "desks" / str(review)
        desk.mkdir(parents=True, exist_ok=True)
        return desk

    def remove(self, review: int) -> None:
        """Delete all of a review's files. Its reviewer must have been stopped."""
        for folder in (self.root / "desks" / str(review), self.root / "aside" / str(review)):
            for path, inner, _ in os.walk(folder):
                for name in inner:  # some tools leave folders that can't be emptied
                    if not os.path.islink(os.path.join(path, name)):
                        os.chmod(os.path.join(path, name), 0o700)
            shutil.rmtree(folder, ignore_errors=True)
            if folder.exists():
                log.warning("%s could not be deleted", folder)

    def branches(self, repo: str, base: str, kept: list[tuple[str, str]]) -> list[dict]:
        """The branches on GitHub. `kept` holds pairs of name and commit; a branch is kept while it contains that
        commit, so that a new branch of the same name isn't."""
        form = "%(refname:short)%00%(objectname)%00%(committerdate:unix)%00%(authorname)"
        out = []
        for line in self._git(
            self._mirror(repo), "for-each-ref", "refs/heads", f"--format={form}"
        ).splitlines():
            name, sha, at, author = line.split("\0")
            keep = any(b == name and self.contains(repo, sha, s) for b, s in kept)
            merged = self.contains(repo, f"refs/heads/{base}", sha)
            out.append(
                {"name": name, "sha": sha, "at": int(at), "author": author, "kept": keep, "merged": merged}
            )
        return out

    def contains(self, repo: str, ref: str, sha: str) -> bool:
        try:
            self._git(self._mirror(repo), "merge-base", "--is-ancestor", sha, ref)
        except RuntimeError:
            return False
        return True

    def pushed(self, repo: str, sha: str) -> bool:
        """Whether a branch on GitHub has this commit."""
        try:
            return bool(
                self._git(self._mirror(repo), "for-each-ref", "--contains", sha, "refs/heads").strip()
            )
        except RuntimeError:
            return False

    def tip(self, repo: str, branch: str) -> str:
        return self._git(self._mirror(repo), "show-ref", "--verify", "--hash", f"refs/heads/{branch}").strip()

    def steps(self, repo: str, old: str, new: str) -> list[dict] | None:
        """What moved a branch from `old` to `new`, oldest first and a merge as one step. None if `old` is no longer
        part of it, so its history was rewritten."""
        mirror = self._mirror(repo)
        if not self._has(repo, old):
            return None  # just fetched, so the branch doesn't contain it any more
        if self._git(mirror, "rev-list", "--max-count=1", old, f"^{new}").strip():
            return None
        # A commit can hold any byte except NUL, so nothing in it can break the fields apart.
        fields = self._git(
            mirror, "log", "--first-parent", "--reverse", "-z", "--format=%H%x00%an%x00%s", f"{old}..{new}"
        ).split("\0")
        return [
            {"sha": fields[i], "author": fields[i + 1], "subject": fields[i + 2]}
            for i in range(0, len(fields) - 2, 3)
        ]

    def overlap(self, repo: str, head: str, reviewed_base: str, base: str) -> set[str]:
        """Files the pull request touches that also changed on the base branch since it was reviewed."""
        mirror = self._mirror(repo)
        start = self._git(mirror, "merge-base", head, reviewed_base).strip()
        return self._names(mirror, start, head) & self._names(mirror, reviewed_base, base)

    # What a reviewer without a shell reads. It comes from git's own storage, so nothing of the pull request is ever
    # written out as a file, and no link, filter or attribute in it can do anything.

    def files(self, repo: str, sha: str, folder: str = "") -> str:
        where = [folder.strip("/") + "/"] if folder.strip("/.") else []
        return self._read(repo, "ls-tree", "-r", "--name-only", sha, "--", *where)

    def text(self, repo: str, sha: str, path: str) -> str:
        return self._read(repo, "cat-file", "blob", f"{sha}:{path}")

    def diff(self, repo: str, base: str, sha: str, path: str = "") -> str:
        where = [path] if path else []
        options = ["--no-ext-diff", "--no-textconv", "--no-color"]
        return self._read(repo, "diff", *options, f"{base}...{sha}", "--", *where)

    def search(self, repo: str, sha: str, words: str, folder: str = "") -> str:
        where = [folder] if folder else []
        found = self._read(repo, "grep", "-nIF", "-e", words, sha, "--", *where, fine=(0, 1))
        return found.replace(f"{sha}:", "")

    def _read(self, repo: str, *args: str, fine=(0,)) -> str:
        """The start of what git prints. Nobody promises that a stranger's file has a sensible size."""
        command = [
            "git",
            "--literal-pathspecs",
            "-c",
            "core.quotePath=false",
            "-C",
            str(self._mirror(repo)),
            *args,
        ]
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            limit = threading.Timer(60, process.kill)
            limit.start()
            try:
                out = process.stdout.read(READ_LIMIT + 1)
                if len(out) > READ_LIMIT:
                    process.kill()
                    return out[:READ_LIMIT].decode(errors="replace") + "\n[cut: too large to show the rest]"
            finally:
                process.stdout.close()
                process.wait()
                limit.cancel()
        if process.returncode not in fine:
            raise RuntimeError(f"git {args[0]} found nothing")
        return out.decode(errors="replace")

    def _names(self, mirror: pathlib.Path, old: str, new: str) -> set[str]:
        return set(self._git(mirror, "diff", "--name-only", "--no-renames", "-z", old, new).split("\0")) - {
            ""
        }

    def _mirror(self, repo: str) -> pathlib.Path:
        return self.root / "mirrors" / (repo.replace("/", "__") + ".git")

    def _git(self, folder: pathlib.Path, *args: str, env: dict | None = None) -> str:
        safe = ["-c", "core.hooksPath=/dev/null", "-c", "protocol.ext.allow=never"]
        command = ["git", *safe, "-C", str(folder), *args]
        done = subprocess.run(
            command,
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=300,
        )
        if done.returncode:
            raise RuntimeError(f"git {args[0]} failed: {done.stderr.strip()[:300]}")
        return done.stdout
