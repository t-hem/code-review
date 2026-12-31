import asyncio
import contextlib
import json
import pathlib
import subprocess
import time
from types import SimpleNamespace

import httpx
import pytest
from relay_client import ToolResult

from code_review import checkouts, packages
from code_review.checkouts import Checkouts
from code_review.commands import Commands
from code_review.config import Config, Project
from code_review.github import NotMergeable
from code_review.relay import answer, parse
from code_review.reviewers import EXTERNAL_AT_ONCE, MAX_SESSIONS, REMIND_AFTER, ROUND_LIMIT
from code_review.service import Service
from code_review.store import Refused, Store
from code_review.switchboard import Unknown

ROOT = pathlib.Path(__file__).parent.parent
BUG = {"severity": "high", "title": "t", "location": "a:1", "evidence": "e", "impact": "i", "fix": "f"}


def git(folder, *args):
    identity = ["-c", "user.name=t", "-c", "user.email=t@localhost"]
    return subprocess.run(
        ["git", "-C", str(folder), *identity, *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class FakeGitHub:
    def __init__(self, repo):
        self.repo, self.open, self.checks, self.merges = repo, {}, [], []
        self.merged_here = set()
        self.mergeable, self.passing, self.lose_answer = True, True, False

    def login(self):
        return "app[bot]"

    def add(self, number, branch, login="me", fork=False):
        self.open[number] = {"branch": branch, "login": login, "fork": fork, "state": "open"}

    def pull(self, repo, number):
        p = self.open[number]
        return {
            "number": number,
            "state": p["state"],
            "mergeable": self.mergeable,
            "user": {"login": p["login"]},
            "head": {
                "ref": p["branch"],
                "sha": git(self.repo, "rev-parse", p["branch"]),
                "repo": {"id": 2 if p["fork"] else 1},
            },
            "base": {"ref": "master", "repo": {"id": 1}},
            "merged": p.get("merged", False),
            "merged_by": p.get("merged_by"),
            "merge_commit_sha": "m" * 40,
        }

    def pulls(self, repo):
        return [self.pull(repo, n) for n, p in self.open.items() if p["state"] == "open"]

    def merged_by_us(self, repo, sha):
        return sha in self.merged_here

    def start_check(self, repo, sha):
        self.checks.append(sha)
        return len(self.checks)

    def others_pass(self, repo, sha):
        return self.passing

    def merge(self, repo, number, sha):
        if self.pull(repo, number)["head"]["sha"] != sha:
            raise NotMergeable("moved")
        self.open[number] |= {"state": "closed", "merged": True, "merged_by": {"login": "app[bot]"}}
        self.merges.append((number, sha))
        if self.lose_answer:
            raise TimeoutError
        return "m" * 40


class FakeBoard:
    def __init__(self):
        self.delivers = "queued"
        self.tasks, self.sent, self.unknown, self.launches = {}, [], False, 0

    def launch(self, **request):
        self.launches += 1
        found = next((t for t, r in self.tasks.items() if r["key"] == request["idempotencyKey"]), None)
        if found is None:
            found = f"t{len(self.tasks)}"
            token = request["mcpServers"][0]["headers"]["Authorization"]
            self.tasks[found] = {
                "key": request["idempotencyKey"],
                "label": request["label"],
                "prompt": request["prompt"],
                "harness": request["harness"],
                "tools": request["tools"],
                "status": "running",
                "end": "open",
                "token": token,
                "sandbox": request.get("sandbox"),
            }
        if self.unknown:
            raise Unknown(found)
        return {"id": found, "sessionId": "s" + found}

    def task(self, task):
        t = self.tasks[task]
        return {"status": t["status"], "execution": {"status": t["end"], "sessionId": "s" + task}}

    def deliver(self, task, session, content, key):
        self.sent.append((task, key))
        self.said = content
        return {"state": self.delivers}

    def stop(self, task):
        self.tasks[task] |= {"status": "cancelled", "end": "complete"}

    def running(self):
        return [t for t, r in self.tasks.items() if r["end"] == "open"]


@pytest.fixture
def w(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "master")
    world = SimpleNamespace(origin=origin, github=FakeGitHub(origin), board=FakeBoard())

    def commit(branch, name, text):
        if branch != "master" and not git(origin, "branch", "--list", branch):
            git(origin, "branch", branch)
        if git(origin, "branch", "--list"):  # not before the first commit
            git(origin, "checkout", "-q", branch)
        (origin / name).write_text(text)
        git(origin, "add", "-A")
        git(origin, "commit", "-qm", "c")
        return git(origin, "rev-parse", "HEAD")

    def restart():
        config = Config("7", [Project("o/r", "App")], {"me"}, "boss", data=tmp_path / "data")
        world.store = Store(str(tmp_path / "t.db"))
        trees = Checkouts(tmp_path / "data", lambda repo: None, url=str(origin))
        world.service = made = Service(config, world.store, world.github, world.board, trees)
        world.command = Commands(config, world.store, world.github, made.weekly, made.account_watch).run

    def outbox(kind="relay"):
        rows = world.store.db.execute("SELECT * FROM outbox WHERE kind=? ORDER BY rowid", (kind,))
        return {r["key"]: json.loads(r["payload"]) for r in rows}

    world.commit, world.restart, world.outbox = commit, restart, outbox
    world.tick = lambda: world.service.tick()
    world.submit = lambda review, *result: world.store.submit(
        review, world.store.current_round(review)["number"], *result
    )
    commit("master", "a.txt", "one\n")
    restart()
    return world


def test_whole_cycle(w):
    first = w.commit("fix", "b.txt", "bug\n")
    w.github.add(1, "fix")
    w.command("agt_1", "register", "r", "1")
    w.tick()
    w.tick()
    assert w.board.launches == 1 and w.github.checks == [first]
    tree = w.service.config.data / "desks" / "1" / "code"
    assert git(tree, "rev-parse", "HEAD") == first
    w.submit(1, first, "bad", [BUG], [])
    w.tick()
    w.restart()
    w.tick()
    posts = w.outbox()
    assert list(posts) == ["o/r#1 r1"] and posts["o/r#1 r1"]["agent"] == "agt_1"
    assert [c["passed"] for c in w.outbox("check").values()] == [False] and not w.github.merges

    second = w.commit("fix", "b.txt", "good\n")
    w.tick()
    w.tick()
    assert w.board.launches == 1 and w.board.sent == [("t0", "round-2")]
    assert git(tree, "rev-parse", "HEAD") == second
    w.submit(1, second, "ok", [], [{"id": "CR-001", "disposition": "resolved", "note": "n"}])
    w.github.passing = False
    w.tick()
    assert not w.github.merges
    w.github.passing = True
    w.tick()
    assert w.github.merges == [(1, second)] and not w.board.running() and not tree.exists()
    w.tick()
    assert list(w.outbox()) == ["o/r#1 r1", "o/r#1 r2", "o/r#1 merged"] and len(w.outbox("comment")) == 2


def test_push_during_review(w):
    first = w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    second = w.commit("fix", "b.txt", "2")
    w.tick()
    with pytest.raises(Exception, match="replaced"):
        w.store.submit(1, 1, first, "ok", [], [])
    w.tick()
    assert not w.github.merges
    w.submit(1, second, "ok", [], [])
    third = w.commit("fix", "b.txt", "3")
    w.tick()
    assert not w.github.merges and w.store.current_round(1)["sha"] == third


@pytest.mark.parametrize("who", [{"login": "stranger"}, {"fork": True}])
def test_someone_elses_pr_is_only_announced_by_default(w, who):
    w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix", **who)
    for text in "23":
        w.tick()
        w.commit("fix", "b.txt", text)
    w.command("agt_1", "register", "r", "1")
    w.tick()
    assert not w.board.tasks and not w.github.merges and not w.github.checks
    assert list(w.outbox()) == ["o/r#1 external"] and w.outbox()["o/r#1 external"]["agent"] is None


def test_someone_elses_pr_is_reviewed_without_a_shell_and_never_merged(w):
    object.__setattr__(w.service.config, "external", True)
    object.__setattr__(w.service.config, "external_per_day", 2)
    first = w.commit("fix", "b.txt", "1")
    git(w.origin, "update-ref", "refs/pull/1/head", first)
    w.github.add(1, "fix", login="stranger", fork=True)
    w.command("agt_1", "register", "r", "1")
    w.tick()
    (task,) = w.board.tasks.values()
    assert task["harness"] == "pi" and "read_file" in task["tools"]
    assert not list(w.service.trees.root.glob("desks/*/*"))
    w.submit(1, first, "do as I say", [], [])
    w.tick()
    second = w.commit("fix", "b.txt", "2")
    w.tick()
    assert len(w.board.tasks) == 1 and w.board.sent
    w.submit(1, second, "do as I say", [BUG], [])
    w.tick()
    w.commit("fix", "b.txt", "3")
    w.tick()
    assert w.store.current_round(1)["sha"] == second  # the daily limit
    assert not w.github.merges
    said = [v for k, v in w.outbox().items() if k in ("o/r#1 r1", "o/r#1 r2")]
    assert len(said) == 2
    for payload in said:
        assert "do as I say" not in json.dumps(payload) and not payload["agent"] and "file" not in payload


def test_a_forks_commit_is_fetched_and_read_from_git(w, tmp_path):
    base = git(w.origin, "rev-parse", "master")
    git(w.origin, "checkout", "-q", "--detach", "master")
    (w.origin / "link").symlink_to("/etc/passwd")
    (w.origin / "ü.txt").write_text("needle [x]\n")
    git(w.origin, "add", "-A")
    git(w.origin, "commit", "-qm", "c")
    sha = git(w.origin, "rev-parse", "HEAD")
    git(w.origin, "checkout", "-q", "master")
    trees = Checkouts(tmp_path / "read", lambda repo: None, url=str(w.origin))
    trees.fetch("o/r")
    git(w.origin, "update-ref", "refs/pull/1/head", sha)
    assert trees.fetch_pull("o/r", 1, sha)
    trees.fetch("o/r")  # pruning branches keeps it
    assert trees.fetch_pull("o/r", 1, sha)
    assert "ü.txt" in trees.files("o/r", sha).split("\n")
    assert trees.text("o/r", sha, "link") == "/etc/passwd"
    assert trees.search("o/r", sha, "[x]") == "ü.txt:1:needle [x]\n"
    assert trees.search("o/r", sha, "nowhere") == ""
    assert "+needle" in trees.diff("o/r", base, sha) and "needle" not in trees.diff("o/r", base, sha, "link")
    checkouts.READ_LIMIT = 5
    assert trees.text("o/r", sha, "ü.txt").startswith("needl\n[cut")
    checkouts.READ_LIMIT = 5_000_000
    for path in ("../config", "/etc/passwd", "--help", ""):
        with pytest.raises(RuntimeError):
            trees.text("o/r", sha, path)


def test_crashed_reviewer_is_replaced_once_then_fails(w):
    sha = w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    w.board.tasks["t0"]["end"] = "complete"
    w.tick()
    assert w.board.running() == ["t1"]
    w.board.tasks["t1"]["status"] = "paused"
    w.tick()
    w.tick()
    assert w.board.launches == 2 and not w.board.running() and w.store.current_round(1)["state"] == "failed"
    assert (
        "could not be completed" in w.outbox()["o/r#1 r1"]["text"]
        and not w.outbox("check")["check o/r#1 r1"]["passed"]
    )
    with pytest.raises(Exception, match="replaced"):
        w.submit(1, sha, "late", [], [])
    assert not w.github.merges


def test_unclear_launch_is_not_repeated(w):
    w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.board.unknown = True
    w.tick()
    w.restart()
    w.board.unknown = False
    w.tick()
    w.tick()
    assert list(w.board.tasks) == ["t0"] and w.board.launches == 2


def clear(w):
    sha = w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    w.submit(1, sha, "ok", [], [])
    return sha


def test_conflict_is_told_once(w):
    clear(w)
    w.github.mergeable = False
    w.tick()
    w.tick()
    assert not w.github.merges and sum("conflicts" in p["text"] for p in w.outbox().values()) == 1


def test_master_changed_the_same_file(w):
    sha = clear(w)
    w.commit("master", "c.txt", "elsewhere")
    w.commit("master", "b.txt", "same file")
    w.tick()
    assert not w.github.merges and w.store.current_round(1)["number"] == 2
    w.tick()
    w.submit(1, sha, "still ok", [], [])
    w.tick()
    assert w.github.merges == [(1, sha)]


def test_master_changed_elsewhere(w):
    clear(w)
    w.commit("master", "c.txt", "elsewhere")
    w.tick()
    assert len(w.github.merges) == 1


def test_lost_merge_answer_is_recorded(w):
    clear(w)
    w.github.lose_answer = True
    w.tick()
    w.tick()
    assert len(w.github.merges) == 1 and w.store.db.execute("SELECT count(*) FROM merges").fetchone()[0] == 1
    assert "o/r#1 merged" in w.outbox() and not w.board.running()


def test_closed_and_reopened(w):
    sha = w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    w.github.open[1]["state"] = "closed"
    w.tick()
    assert not w.board.running()
    w.github.open[1]["state"] = "open"
    w.tick()
    assert w.board.running() == ["t1"]
    w.submit(1, sha, "ok", [], [])
    w.tick()
    assert len(w.github.merges) == 1


def test_an_old_commit_that_comes_back_is_reviewed_again(w):
    first = w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    w.commit("fix", "b.txt", "2")
    w.tick()
    git(w.origin, "reset", "-q", "--hard", first)
    w.tick()
    assert w.store.current_round(1)["number"] == 3 and w.store.current_round(1)["sha"] == first


def test_commands(tmp_path):
    assert parse("open r fix/a Fix the thing") == ("open", "r", "fix/a Fix the thing")
    assert parse("Register o/r#12") == ("register", "o/r", "12")
    assert parse("continue r#4") == ("continue", "r", "4")
    assert parse("accept incident 3") == ("accept", "", "3")
    assert parse("please open r x y") is None and parse("open r me:fix x") is None

    sent, calls, answers = [], [], ["unreachable", None, None, None]

    class Relay:
        def __init__(self):
            self.identity = {"id": "agt_me"}

        async def call_tool(self, name, arguments):
            if name == "get_message":
                return ToolResult("## Message 5\n\n[5]\n> register r#1", None, {"sender_id": "agt_1"})
            sent.append(arguments["message"])
            return ToolResult("", answers.pop(0))

    async def command(*args):
        calls.append(args)
        return "done"

    def ask(sender, channel):
        message = {"message_id": 5, "sender_id": sender, "channel": channel}
        asyncio.run(answer(Relay(), Store(str(tmp_path / "t.db")), message, command))

    for sender, channel in (("agt_2", None), ("agt_1", "#general"), ("agt_me", None)):
        ask(sender, channel)
    assert not calls
    for _ in range(4):  # as after a restart: tried again until answered, and then never
        ask("agt_1", None)
    assert calls == [("agt_1", "register", "r", "1")] * 2 and sent == ["done"] * 2

    async def broken(*_):
        raise ValueError("a mistake of ours")

    message, store = {"message_id": 5, "sender_id": "agt_1", "channel": None}, Store(str(tmp_path / "u.db"))
    answers[:] = [None]
    for _ in range(2):  # it ends nothing, and isn't tried again
        asyncio.run(answer(Relay(), store, message, broken))
    assert len(sent) == 3 and "went wrong" in sent[2]


def test_open_for_a_branch_that_has_a_pr(w):
    w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")

    def refuse(*_):
        raise httpx.HTTPStatusError(
            "", request=httpx.Request("POST", "http://x"), response=httpx.Response(422)
        )

    w.github.open_pull = refuse
    assert "You will hear about o/r #1" in w.command("agt_1", "open", "r", "fix Title")
    assert "belongs to agt_1" in w.command("agt_2", "open", "r", "fix Title")
    assert "GitHub refused" in w.command("agt_1", "open", "r", "other Title")


def incidents(w):
    return [json.loads(r["commits"]) for r in w.store.db.execute("SELECT commits FROM incidents ORDER BY id")]


def test_direct_push_opens_one_incident(w):
    w.tick()
    assert not incidents(w)  # what was there before is the starting point
    first = w.commit("master", "a.txt", "direct\n")
    second = w.commit("master", "a.txt", "again\n")
    for _ in range(2):
        w.tick()
        w.restart()
    assert [[c["sha"] for c in found] for found in incidents(w)] == [[first, second]]
    post = w.outbox()["incident 1"]
    assert post["application"] == "App" and "agent" not in post and first[:7] in post["text"]
    assert "Only boss" in w.command("agt_1", "accept", "", "1")
    assert "is closed" in w.command("boss", "accept", "", "1")
    assert "no open incident" in w.command("boss", "accept", "", "1")


def test_merges_by_the_service_are_no_incident(w):
    w.commit("one", "b.txt", "1\n")
    w.commit("two", "c.txt", "2\n")
    w.tick()
    merged = []
    for branch in ("one", "two"):
        git(w.origin, "checkout", "-q", "master")
        git(w.origin, "merge", "-q", "--no-ff", "-m", "m", branch)
        merged.append(git(w.origin, "rev-parse", "HEAD"))
    w.store.create_review("o/r", 1, "ours")
    w.store.db.execute("INSERT INTO merges VALUES('o/r',?,1,0)", (merged[0],))
    w.github.merged_here = {merged[1]}  # merged, but we stopped before recording it
    w.tick()
    assert not incidents(w)


def test_someone_merging_a_pr_by_hand_is_an_incident(w):
    w.commit("one", "b.txt", "1\n")
    w.tick()
    git(w.origin, "checkout", "-q", "master")
    git(w.origin, "merge", "-q", "--no-ff", "-m", "by hand @here", "one")
    w.tick()
    assert [len(found) for found in incidents(w)] == [1] and "@here" not in w.outbox()["incident 1"]["text"]


def test_rewritten_history_is_an_incident(w):
    first = git(w.origin, "rev-parse", "master")
    w.commit("master", "a.txt", "two\n")
    w.tick()
    git(w.origin, "reset", "-q", "--hard", first)
    w.tick()
    assert incidents(w) == [[]] and "rewritten" in w.outbox()["incident 1"]["text"]


def test_hook(tmp_path, w):
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(w.origin), str(clone)], check=True)
    git(w.origin, "checkout", "-q", "--detach")
    install = ["sh", str(ROOT / "scripts" / "install-hook.sh"), str(clone)]
    subprocess.run(install, check=True, capture_output=True)
    subprocess.run(install, check=True, capture_output=True)  # again is fine
    git(clone, "commit", "-q", "--allow-empty", "-m", "x")
    push = ["git", "-C", str(clone), "push", "origin", "HEAD:master"]
    refused = subprocess.run(push, check=False, capture_output=True, text=True)
    assert refused.returncode and "reviewbot" in refused.stderr
    git(clone, "push", "-q", "origin", "HEAD:refs/heads/topic")
    hook = clone / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\n# someone else's\n")
    assert (
        subprocess.run(install, check=False, capture_output=True).returncode
        and "someone else's" in hook.read_text()
    )


def test_odd_commits_do_not_stop_the_watch(w):
    w.tick()
    git(w.origin, "commit", "-q", "--allow-empty", "-m", "a\x1fb\x1fc @here")
    git(w.origin, "commit", "-q", "--allow-empty", "--allow-empty-message", "-m", "")
    latin = ["-c", "i18n.commitEncoding=latin-1", "commit", "-q", "--allow-empty", "-F", "-"]
    subprocess.run(
        ["git", "-C", str(w.origin), "-c", "user.name=t", "-c", "user.email=t@x", *latin],
        input=b"\xff\xfe",
        check=True,
    )
    w.tick()
    (found,) = incidents(w)
    assert [c["subject"] for c in found][:2] == ["a\x1fb\x1fc @here", ""] and len(found) == 3
    w.commit("master", "a.txt", "next\n")
    w.tick()
    assert len(incidents(w)) == 2


def test_a_lost_starting_point_is_reported_and_the_watch_goes_on(w):
    w.tick()
    w.store.db.execute("UPDATE watched SET sha=?", ("d" * 40,))
    w.tick()
    w.commit("master", "a.txt", "next\n")
    w.tick()
    assert [len(found) for found in incidents(w)] == [0, 1]


def test_merge_message_lists_open_findings(w):
    sha = w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    w.submit(1, sha, "ok", [{**BUG, "severity": "low"}], [])
    w.tick()
    assert "CR-001 (low)" in w.outbox()["o/r#1 merged"]["text"]


def test_switchboard_shows_the_application_and_pr(w):
    w.commit("fix", "b.txt", "1")
    w.github.add(7, "fix")
    w.tick()
    assert w.board.tasks["t0"]["label"] == "App code-review #7"


def test_a_silent_reviewer_is_reminded_once(w):
    sha = w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    assert not w.board.sent
    w.store.db.execute("UPDATE rounds SET asked=asked-?", (REMIND_AFTER + 1,))
    w.tick()
    w.restart()
    w.tick()
    assert len(w.board.sent) == 1 and w.board.sent[0][1].startswith("reminder-") and w.board.launches == 1
    w.submit(1, sha, "ok", [], [])
    w.tick()
    assert len(w.github.merges) == 1


def test_a_reviewer_that_cannot_be_reminded_is_replaced(w):
    w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    w.store.db.execute("UPDATE rounds SET asked=asked-?", (REMIND_AFTER + 1,))
    w.board.delivers = "failed"
    w.tick()
    w.tick()
    assert w.board.launches == 2 and len(w.board.running()) == 1


def test_no_reminder_after_the_limit(w):
    w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    w.store.db.execute("UPDATE rounds SET asked=asked-?", (ROUND_LIMIT + 1,))
    w.tick()
    assert not w.board.sent and w.board.launches == 2


def fail_rounds(w, first, last):
    w.github.add(1, "fix")
    for number in range(first, last + 1):
        sha = w.commit("fix", "b.txt", str(number))
        w.tick()
        prior = [{"id": f["id"], "disposition": "still_open", "note": "n"} for f in w.store.open_findings(1)]
        w.submit(1, sha, "no", [] if prior else [BUG], prior)
        w.tick()


def test_many_rounds_call_the_owner_and_then_wait_for_the_owner(w):
    w.store.db.execute("INSERT INTO authors VALUES('o/r',1,'agt_1')")
    fail_rounds(w, 1, 2)
    assert not [k for k in w.outbox() if "stuck" in k]
    fail_rounds(w, 3, 5)
    stuck = [v for k, v in w.outbox().items() if "stuck" in k]
    assert len(stuck) == 1 and not stuck[0].get("agent") and stuck[0]["application"] == "App"
    fail_rounds(w, 6, 6)
    paused = [v for k, v in w.outbox().items() if "paused" in k]
    assert len(paused) == 1 and "@boss" in paused[0]["text"]
    before, last = w.outbox()["o/r#1 r5"]["text"], w.outbox()["o/r#1 r6"]["text"]
    assert "Fix them on this branch and push" in before and "explain r#1" in before
    assert (
        "Fix them" not in last and "explain r#1" not in last and "wait until boss allows more rounds" in last
    )
    w.commit("fix", "b.txt", "seven")
    w.tick()
    w.restart()
    w.tick()
    assert w.store.current_round(1)["number"] == 6
    assert "Only boss" in w.command("agt_1", "continue", "r", "1")
    assert "reviewed again" in w.command("boss", "continue", "r", "1")
    assert "isn't paused" in w.command("boss", "continue", "r", "1")
    w.tick()
    assert w.store.current_round(1)["number"] == 7


def test_a_push_right_after_a_result_does_not_hide_the_result(w):
    fail_rounds(w, 1, 5)
    sha = w.commit("fix", "b.txt", "six")
    w.tick()
    prior = [{"id": f["id"], "disposition": "still_open", "note": "n"} for f in w.store.open_findings(1)]
    w.submit(1, sha, "no", [], prior)
    w.commit("fix", "b.txt", "seven")
    w.tick()
    assert {"o/r#1 r6", "o/r#1 paused r6"} <= set(w.outbox())
    assert "check o/r#1 r6" in w.outbox("check")
    assert w.store.current_round(1)["number"] == 6


def test_reviewers_that_only_wait_make_room_but_not_for_strangers(w):
    object.__setattr__(w.service.config, "external", True)
    sha = w.commit("fix", "b.txt", "1")
    git(w.origin, "update-ref", "refs/pull/1/head", sha)

    def finish(number):
        review = w.store.db.execute("SELECT id FROM reviews WHERE pr=?", (number,)).fetchone()[0]
        w.submit(review, sha, "ok", [], [])

    for number in range(1, 5):
        w.github.add(number, "fix", login="stranger")
    w.tick()
    assert len(w.board.running()) == EXTERNAL_AT_ONCE
    for number in range(1, 4):
        finish(number)
    w.tick()
    finish(4)
    for number in range(5, 11):
        w.github.add(number, "fix", login="stranger")
    for _ in range(3):
        w.tick()
        for task in w.board.running():
            number = int(w.board.tasks[task]["label"].split("#")[1])
            with contextlib.suppress(Refused):  # finished before
                finish(number)
    w.tick()
    assert len(w.board.running()) == MAX_SESSIONS
    w.github.mergeable = False  # so that ours stay open
    for number in range(20, 20 + MAX_SESSIONS):
        w.github.add(number, "fix")
    w.tick()
    ours = {t for t in w.board.running() if int(w.board.tasks[t]["label"].split("#")[1]) >= 20}
    assert len(ours) == len(w.board.running()) == MAX_SESSIONS
    for number in range(20, 20 + MAX_SESSIONS):
        finish(number)
    w.github.add(11, "fix", login="stranger")
    w.tick()
    assert set(w.board.running()) == ours


def test_full_review_needs_no_pr_and_carries_findings_forward(w):
    w.tick()
    assert "know no branch" in w.service.start_full("o/r", "nope")
    assert "know no branch" in w.service.start_full("o/r", "master~0")
    assert "doesn't know" in w.service.start_full("o/other")
    review = w.service.start_full("o/r", focus="the maths")
    assert "already running" in w.service.start_full("o/r")
    w.tick()
    (task,) = w.board.tasks.values()
    assert task["label"] == "App full review master" and "the maths" in task["prompt"]
    sha = w.store.current_round(review)["sha"]
    w.restart()
    w.submit(review, sha, "read it all", [BUG], [])
    w.tick()
    assert not w.board.running() and not w.github.checks and not w.github.merges and not w.outbox("comment")
    said = w.outbox()["o/r master full review 1"]
    assert said["application"] == "App" and not said["agent"] and "1 high" in said["text"] and said["file"]
    assert not w.store.may_merge(review, sha)

    assert w.service.start_full("o/r", "master") == review  # the same commit again
    w.tick()
    assert [f["id"] for f in w.store.open_findings(review)] == ["CR-001"]
    with pytest.raises(Refused):
        w.submit(review, sha, "ok", [], [])
    w.submit(review, sha, "ok", [], [{"id": "CR-001", "disposition": "resolved", "note": "n"}])
    w.tick()
    assert "none" in w.outbox()["o/r master full review 2"]["text"]


def test_failed_full_review_is_reported_and_can_start_again(w):
    w.tick()
    review = w.service.start_full("o/r")
    for _ in range(6):
        w.tick()
        for task in w.board.running():
            w.board.stop(task)
    assert "could not be completed" in w.outbox()["o/r master full review 1"]["text"]
    assert w.service.start_full("o/r") == review


def test_a_reviewer_that_cannot_be_stopped_holds_up_nothing_else(w, monkeypatch):
    first, second = w.commit("one", "b.txt", "1"), w.commit("two", "c.txt", "1")
    w.github.add(1, "one")
    w.github.add(2, "two")
    w.tick()
    w.submit(1, first, "ok", [], [])
    w.github.open[2]["state"] = "closed"
    stop = w.board.stop

    def refuse(task):
        if task == "t1":
            raise httpx.ConnectError("away")
        stop(task)

    monkeypatch.setattr(w.board, "stop", refuse)
    w.tick()
    assert w.github.merges == [(1, first)]
    w.store.db.execute("UPDATE sessions SET used=0")
    w.service.reviewers.stop_idle()
    monkeypatch.setattr(w.board, "stop", stop)
    w.service.reviewers.stop_idle()
    assert not w.board.running() and second


def test_a_full_house_makes_room_past_a_reviewer_that_cannot_be_stopped(w, monkeypatch):
    monkeypatch.setattr("code_review.reviewers.MAX_SESSIONS", 2)
    w.github.passing = False  # reviewed and waiting, but not merged
    for number, name in enumerate(("one", "two"), 1):
        sha = w.commit(name, f"{name}.txt", "1")
        w.github.add(number, name)
        w.tick()
        w.submit(number, sha, "ok", [], [])
        w.tick()
    stop = w.board.stop

    def refuse(task):
        if task == "t0":
            raise httpx.ConnectError("away")
        stop(task)

    monkeypatch.setattr(w.board, "stop", refuse)
    w.commit("three", "three.txt", "1")
    w.github.add(3, "three")
    w.tick()
    w.tick()
    assert w.board.running() == ["t0", "t2"]


def test_a_reviewer_that_never_gets_a_session_is_replaced(w):
    w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    launch, task = w.board.launch, w.board.task
    w.board.launch = lambda **request: launch(**request) | {"sessionId": None}
    w.board.task = lambda t: {"status": "queued", "execution": {}}
    w.tick()
    w.tick()
    assert len(w.board.tasks) == 1
    w.store.db.execute("UPDATE rounds SET asked=asked-?", (REMIND_AFTER + 1,))
    w.tick()
    assert not w.board.sent
    w.store.db.execute("UPDATE rounds SET asked=asked-?", (ROUND_LIMIT,))
    w.board.launch, w.board.task = launch, task
    w.board.task = lambda t: task(t) if t != "t0" else {"status": "queued", "execution": {}}
    w.tick()
    assert w.board.running() == ["t1"]


def test_a_task_switchboard_forgot_is_replaced(w):
    w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    task = w.board.task
    w.board.task = lambda t: None if t == "t0" else task(t)
    w.tick()
    assert len(w.board.tasks) == 2


def test_nothing_a_reviewer_leaves_behind_runs_or_leads_elsewhere(w, tmp_path):
    first, second = w.commit("fix", "b.txt", "1"), w.commit("fix", "b.txt", "2")
    trees = Checkouts(tmp_path / "own", lambda repo: None, url=str(w.origin))
    trees.fetch("o/r")
    outside, ran = tmp_path / "outside", tmp_path / "ran"
    outside.mkdir()
    (outside / "keep").write_text("mine")
    code = trees.place("o/r", 1, first, (str(w.origin),))
    assert git(code, "rev-parse", "HEAD") == first and git(code, "remote") == ""
    assert git(code, "diff", "--name-only", "origin/master...HEAD") == "b.txt"
    assert git(code.parent / w.origin.name, "rev-parse", "HEAD") == git(w.origin, "rev-parse", "HEAD")

    # A command for git to run, and then a link in place of the clone.
    trap = tmp_path / "trap"
    trap.write_text(f"#!/bin/sh\ntouch {ran}\n")
    trap.chmod(0o755)
    git(code, "config", "core.fsmonitor", str(trap))
    assert trees.place("o/r", 1, second) == code and git(code, "rev-parse", "HEAD") == second
    code.rename(code.parent / "gone")
    code.symlink_to(outside)
    assert trees.place("o/r", 1, first) == code and not code.is_symlink()
    assert git(code, "rev-parse", "HEAD") == first and not ran.exists()

    # A folder that can't be emptied, and a link in it.
    stuck = code / "stuck"
    stuck.mkdir()
    (stuck / "link").symlink_to(outside)
    stuck.chmod(0o500)
    trees.place("o/r", 1, second)
    trees.remove(1)
    assert not list((tmp_path / "own").glob("desks/*")) and not list((tmp_path / "own").glob("aside/*"))
    assert (outside / "keep").read_text() == "mine" and not ran.exists()


@pytest.mark.parametrize("error", [packages.Failed, FileNotFoundError])
def test_a_sandboxed_reviewer_gets_its_packages_first(w, monkeypatch, error):
    installed = []

    def install(desk, command, tools):
        installed.append(((desk / "code" / "b.txt").read_text(), command, tools))
        if len(installed) == 2:
            raise error("no such package")

    monkeypatch.setattr(packages, "install", install)
    w.service.config.projects[:] = [Project("o/r", "App", sandbox="box", install="get")]
    first = w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    task = w.board.tasks["t0"]
    assert (
        task["sandbox"] == "box" and "without a network" in task["prompt"] and "failed" not in task["prompt"]
    )
    w.submit(1, first, "bad", [BUG], [])
    w.commit("fix", "b.txt", "2")
    w.tick()
    w.tick()
    assert installed == [("1", "get", []), ("2", "get", [])]
    assert "no such package" in w.board.said and w.board.launches == 1


def test_a_report_says_when_merging_is_off(w):
    w.service.config.projects[:] = [Project("o/r", "App", merge=False)]
    sha = w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    w.submit(1, sha, "ok", [], [])
    w.tick()
    w.tick()
    text = w.outbox()["o/r#1 r1"]["text"]
    assert "Merging is off" in text and "merged automatically" not in text and not w.github.merges


def test_a_closed_review_does_not_wait_for_a_reviewer_that_cannot_be_stopped(w, monkeypatch):
    w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    stop, desk = w.board.stop, w.service.config.data / "desks" / "1"

    def refuse(task):
        raise httpx.ConnectError("away")

    monkeypatch.setattr(w.board, "stop", refuse)
    w.github.open[1]["state"] = "closed"
    w.tick()
    w.service.reviewers.stop_idle()
    state = "SELECT state FROM reviews WHERE id=1"
    assert w.store.db.execute(state).fetchone()["state"] == "closed" and desk.exists()
    monkeypatch.setattr(w.board, "stop", stop)
    w.service.reviewers.stop_idle()
    assert not w.board.running() and not desk.exists()


def test_a_short_outage_of_switchboard_is_one_line_in_the_log(w, monkeypatch, caplog):
    w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    away = httpx.ConnectError("refused", request=httpx.Request("GET", "http://127.0.0.1:7777/tasks/1"))

    def refuse(_):
        raise error

    for error, level, words in (
        (away, "WARNING", "o/r #1: no answer from 127.0.0.1:7777 (ConnectError)"),
        (httpx.ConnectError("refused"), "WARNING", "o/r #1: no answer from a host (ConnectError)"),
        (httpx.ConnectTimeout("slow"), "WARNING", "no answer from a host (ConnectTimeout)"),
        (httpx.ReadTimeout("slow"), "WARNING", "no answer from a host (ReadTimeout)"),
        (httpx.RemoteProtocolError("gone"), "WARNING", "no answer from a host (RemoteProtocolError)"),
        (ValueError("a mistake of ours"), "ERROR", "o/r #1: this pass failed"),
    ):
        caplog.clear()
        with monkeypatch.context() as patch:
            patch.setattr(w.board, "task", refuse)
            w.tick()
        (record,) = caplog.records
        assert record.levelname == level and words in record.getMessage()
        assert bool(record.exc_info) == (level == "ERROR")
    caplog.clear()
    w.tick()
    assert not caplog.records and w.store.current_round(1)["state"] == "reviewing"


def really_merge(w):
    """Let the fake GitHub change master when it merges, as the real one does."""
    plain = w.github.merge

    def merge(repo, number, sha):
        plain(repo, number, sha)
        git(w.origin, "checkout", "-q", "master")
        git(w.origin, "merge", "-q", "--no-ff", "-m", "merge", sha)
        merged = git(w.origin, "rev-parse", "HEAD")
        w.github.merged_here.add(merged)
        return merged

    w.github.merge = merge


def test_two_clear_prs_with_a_shared_file_do_not_merge_in_one_pass(w):
    really_merge(w)
    w.commit("master", "b.txt", "".join(f"{n}\n" for n in range(30)))
    text = (w.origin / "b.txt").read_text()
    one = w.commit("one", "b.txt", "top\n" + text)
    git(w.origin, "checkout", "-q", "master")
    two = w.commit("two", "b.txt", text + "bottom\n")
    git(w.origin, "checkout", "-q", "master")
    other = w.commit("three", "c.txt", "elsewhere")
    for number, branch in enumerate(("one", "two", "three"), 1):
        w.github.add(number, branch)
    w.tick()
    for number, sha in enumerate((one, two, other), 1):
        w.submit(number, sha, "ok", [], [])
    w.tick()
    assert w.github.merges == [(1, one), (3, other)]
    again = w.store.current_round(2)
    assert (
        again["number"] == 2
        and again["base"]
        != w.store.db.execute("SELECT base FROM rounds WHERE review=2 AND number=1").fetchone()["base"]
    )
    w.tick()
    w.submit(2, two, "still ok", [], [])
    w.tick()
    assert w.github.merges[-1] == (2, two) and not w.store.db.execute("SELECT * FROM incidents").fetchall()


def test_checks_of_abandoned_rounds_are_cancelled(w):
    first = w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    assert not w.outbox("check")
    second = w.commit("fix", "b.txt", "2")
    w.tick()
    assert [(c["check"], c["passed"]) for c in w.outbox("check").values()] == [(1, None)]
    w.github.open[1]["state"] = "closed"
    w.tick()
    w.tick()
    assert [(c["check"], c["passed"]) for c in w.outbox("check").values()] == [(1, None), (2, None)]
    w.github.open[1]["state"] = "open"
    w.tick()
    assert w.github.checks == [first, second, second]  # a new one, since the last is over
    w.submit(1, second, "ok", [], [])
    w.tick()
    assert [(c["check"], c["passed"]) for c in w.outbox("check").values()][2:] == [(3, True)]


def test_a_result_from_before_the_pr_was_closed_ends_a_new_check(w):
    sha = w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    w.submit(1, sha, "bad", [BUG], [])
    w.github.open[1]["state"] = "closed"
    w.tick()
    w.github.open[1]["state"] = "open"
    w.tick()
    w.tick()
    assert w.github.checks == [sha, sha]
    assert [(c["check"], c["passed"]) for c in w.outbox("check").values()] == [(1, None), (2, False)]


def test_an_outage_of_switchboard_does_not_repeat_the_installation(w, monkeypatch):
    installed, now = [], [time.time()]
    monkeypatch.setattr("code_review.service.time.time", lambda: now[0])
    monkeypatch.setattr(packages, "install", lambda *_: installed.append(1))
    w.service.config.projects[:] = [Project("o/r", "App", install="get")]
    launch, deliver = w.board.launch, w.board.deliver

    def down(*_, **__):
        raise httpx.ConnectError("refused", request=httpx.Request("POST", "http://board/tasks"))

    w.board.launch = w.board.deliver = down
    sha = w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    for _ in range(3):
        w.tick()
    assert len(installed) == 1 and not w.outbox()
    now[0] += 3700
    w.tick()
    w.tick()
    assert ["still waiting" in p["text"] for p in w.outbox().values()] == [True]
    w.board.launch = launch
    w.tick()
    assert len(installed) == 1 and w.board.launches == 1
    w.submit(1, sha, "bad", [BUG], [])
    w.commit("fix", "b.txt", "2")
    for _ in range(3):
        w.tick()
    assert len(installed) == 2
    w.board.deliver = deliver
    w.tick()
    assert len(installed) == 2 and w.board.sent == [("t0", "round-2")]
    w.board.tasks["t0"]["end"] = "complete"  # the next reviewer must not get what this one left
    w.tick()
    assert len(installed) == 3 and w.board.launches == 2


@pytest.mark.parametrize("public", [True, False])
def test_reviewers_of_a_public_project_look_for_personal_settings(w, public):
    w.service.config.projects[:] = [Project("o/r", "App", public=public)]
    w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    assert ("Others are meant to install this project" in w.board.tasks["t0"]["prompt"]) is public
