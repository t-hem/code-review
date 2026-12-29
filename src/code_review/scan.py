"""Runs on each host, sent over SSH, so it uses only the standard library. It reads and changes nothing."""

import json
import os
import subprocess
import sys
import time

SKIP = {"node_modules", ".cache", ".venv", "venv", ".local", ".git"}


def git(folder, *args):
    done = subprocess.run(
        ["git", "--no-optional-locks", "-C", folder, *args],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    return done.stdout if done.returncode == 0 else None


def clones(home, depth=4):
    """Every checkout below the home folder, by its shared git folder, so that linked worktrees count once."""
    found = {}
    for folder, names, files in os.walk(home):
        if ".git" in names or ".git" in files:
            common = git(folder, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if common:
                found.setdefault(common.strip(), folder)
        if folder[len(home) :].count("/") >= depth:
            names[:] = []
        names[:] = [n for n in names if n not in SKIP]
    return found


def modified(path):
    try:
        return os.lstat(path).st_mtime
    except OSError:
        return 0


def used_folders():
    """Where running programs are, such as an agent in its checkout."""
    found = set()
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            found.add(os.readlink(f"/proc/{pid}/cwd"))
        except OSError:
            pass
    return found


def worktrees(folder, used):
    out = []
    for block in (git(folder, "worktree", "list", "--porcelain", "-z") or "").split("\0\0"):
        facts = dict(line.partition(" ")[::2] for line in block.split("\0") if line)
        if "worktree" not in facts or "bare" in facts:
            continue
        path = facts["worktree"]
        tree = {"path": path, "branch": facts.get("branch", "").replace("refs/heads/", "", 1)}
        tree |= {"sha": facts.get("HEAD", ""), "missing": not os.path.isdir(path), "dirty": 0, "at": 0}
        if not tree["missing"]:
            changed = [c for c in (git(path, "status", "--porcelain", "-z") or "").split("\0") if c]
            log = (git(path, "rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD") or "").strip()
            times = [modified(os.path.join(path, c[3:])) for c in changed[:2000]]
            tree |= {"dirty": len(changed), "at": max([modified(log), *times])}
        # Commits that only this folder leads to, since it is on no branch.
        lost = (
            "" if tree["branch"] else git(folder, "rev-list", tree["sha"], "--not", "--branches", "--remotes")
        )
        tree["alone"] = (lost or "").split()[:1000]
        tree["used"] = any(u == path or u.startswith(path + "/") for u in used)
        out.append(tree)
    return out


def branches(folder, kept):
    out = []
    form = "%(refname:short)%00%(objectname)%00%(committerdate:unix)%00%(authorname)"
    for line in (git(folder, "for-each-ref", "refs/heads", f"--format={form}") or "").splitlines():
        name, sha, at, author = line.split("\0")
        log = (
            git(folder, "rev-parse", "--path-format=absolute", "--git-path", f"logs/refs/heads/{name}") or ""
        )
        alone = (git(folder, "rev-list", "--max-count=1000", sha, "--not", "--remotes") or "").split()
        keep = any(
            b == name and git(folder, "merge-base", "--is-ancestor", s, sha) is not None for b, s in kept
        )
        out.append({"name": name, "sha": sha, "at": max(int(at), modified(log.strip())), "author": author})
        out[-1] |= {"alone": alone, "kept": keep}
    return out


def main(repos):
    """`repos` gives each repository on GitHub the branches to keep, as pairs of name and commit."""
    used, out = used_folders(), []
    for folder in clones(os.path.expanduser("~")).values():
        url = (git(folder, "remote", "get-url", "origin") or "").strip().removesuffix(".git").lower()
        repo = next((r for r in repos if url.endswith(("/" + r.lower(), ":" + r.lower()))), None)
        if repo:
            trees = worktrees(folder, used)
            path = trees[0]["path"] if trees else folder
            out.append({"repo": repo, "path": path, "worktrees": trees})
            out[-1]["branches"] = branches(folder, repos[repo])
            stashes = (git(folder, "stash", "list", "--format=%H %ct") or "").splitlines()
            out[-1]["stashes"] = [line.split() for line in stashes]
    json.dump({"at": time.time(), "home": os.path.expanduser("~"), "clones": out}, sys.stdout)
