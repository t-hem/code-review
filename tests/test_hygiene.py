import json
import os
import socket
import subprocess
import sys
import time

import pytest
from test_service import BUG, git, w  # noqa: F401

from code_review import hygiene
from code_review.relay import parse
from code_review.report import full

HOST = socket.gethostname()
OLD = str(int(time.time()) - 40 * hygiene.DAY)


def test_a_bad_schedule_is_refused():
    for bad in ("Sunday 22:00", "sun 22:00", "22:00", "Sun 24:00"):
        with pytest.raises(ValueError, match="must look like"):
            hygiene.last_due(bad, 0)


def test_the_post_says_when_it_was_cut():
    item = {"where": "h", "what": "branch", "name": "b", "at": 1, "risk": "", "sha": "s"}
    text, cut = hygiene.describe("o/r", [item] * 25, {}, "")
    assert not cut and "attached" not in text
    text, cut = hygiene.describe("o/r", [item] * 25, {"away": "can't be reached"}, "")
    assert cut and "1 more in the attached file" in text
    assert hygiene.describe("o/r", [], {}, "") == ("", False)


def at(text):
    return time.mktime(time.strptime(text, "%Y-%m-%d %H:%M"))


def test_last_due():
    sunday = at("2026-12-27 22:00")
    assert hygiene.last_due("Sun 22:00", at("2026-12-29 17:00")) == sunday
    assert hygiene.last_due("Sun 22:00", sunday) == sunday
    assert hygiene.last_due("Sun 22:00", sunday - 60) == at("2026-12-20 22:00")


@pytest.fixture
def home(w, tmp_path, monkeypatch):  # noqa: F811
    """A clone with work from 40 days ago, on a host whose home folder is `home`."""
    home = tmp_path / "home"
    home.mkdir()
    env = {"GIT_AUTHOR_DATE": f"{OLD} +0000", "GIT_COMMITTER_DATE": f"{OLD} +0000"}
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    git(w.origin, "checkout", "-qb", "stale")
    git(w.origin, "commit", "-q", "--allow-empty", "-m", "s")
    git(w.origin, "branch", "retired")
    git(w.origin, "checkout", "-q", "master")
    clone = home / "work" / "app"
    subprocess.run(["git", "clone", "-q", str(w.origin), str(clone)], check=True)
    git(clone, "remote", "set-url", "origin", "git@github.com:o/r.git")
    for branch in ("lost", "demo", "merged"):
        git(clone, "checkout", "-qb", branch, "origin/retired" if branch == "merged" else "origin/master")
        if branch != "merged":
            git(clone, "commit", "-q", "--allow-empty", "-m", branch)
    git(clone, "checkout", "-q", "master")
    git(clone, "worktree", "add", "-q", "-b", "wt", str(home / "wt"), "origin/master")
    (home / "wt" / "notes.txt").write_text("x")
    git(clone, "worktree", "add", "-q", "--detach", str(home / "gone"))
    subprocess.run(["rm", "-r", str(home / "gone")], check=True)
    git(clone, "worktree", "add", "-q", "--detach", str(home / "loose"))
    git(home / "loose", "commit", "-q", "--allow-empty", "-m", "loose")
    (clone / "a.txt").write_text("changed")
    git(clone, "stash", "-q")
    for folder, _, files in os.walk(home):
        for name in files:
            os.utime(os.path.join(folder, name), (int(OLD), int(OLD)))
    for name in env:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(home))
    object.__setattr__(w.service.config, "hosts", [HOST, "away"])
    real = hygiene.on_host

    def on_host(host, *command, text=""):
        if host == "away":
            raise OSError("can't be reached")
        return real(host, sys.executable, *command[1:], text=text)

    monkeypatch.setattr(hygiene, "on_host", on_host)
    w.github.deletes_branches = lambda repo: True
    w.tick()
    return home


def names(w):  # noqa: F811
    row = w.store.db.execute("SELECT result FROM checkups ORDER BY id DESC LIMIT 1").fetchone()
    return {(i["where"].split(":")[0], i["what"], i["name"]): i["risk"] for i in json.loads(row[0])["items"]}


def test_forgotten_work_is_listed_and_kept_branches_are_not(w, home):  # noqa: F811
    w.service.weekly.checkup("one")
    found = names(w)
    assert found[(HOST, "branch", "lost")].startswith("1 commit not on GitHub")
    assert found[(HOST, "branch", "merged")] == ""
    assert found[(HOST, "worktree", "wt")] == "1 uncommitted file"
    assert (HOST, "branch", "master") not in found
    assert [r for (_, what, _), r in found.items() if what == "worktree" and "gone" in r]
    ((loose, risk),) = [(n, r) for (_, what, n), r in found.items() if what == "worktree at"]
    assert risk == "1 commit on no branch and not on GitHub"
    assert found[(HOST, "git", "stash")] == "1 stashed change"
    assert "not merged" in found[("GitHub", "branch", "stale")]
    text = w.outbox()["o/r check one"]["text"]
    assert "away can't be reached" in text and "retain r <branch>" in text

    assert parse("retain r demo") == ("retain", "r", "demo")
    assert "leaves demo alone" in w.service.command("agt_1", "retain", "r", "demo")
    assert "leaves stale alone" in w.service.command("agt_1", "retain", "r", "stale")
    assert "leaves stash alone" in w.service.command("agt_1", "retain", "r", "stash")
    assert f"leaves {loose} alone" in w.service.command("agt_1", "retain", "r", loose)
    assert "know no branch" in w.service.command("agt_1", "retain", "r", "nope")
    w.service.weekly.checkup("two")
    left = names(w)
    assert not [k for k in left if k[2] in ("stash", loose)]
    assert (HOST, "branch", "demo") in found and (HOST, "branch", "demo") not in left
    assert ("GitHub", "branch", "stale") not in left and ("GitHub", "branch", "retired") in left
    # Another branch that takes the name of a kept one is not kept.
    git(home / "work" / "app", "branch", "-qf", "demo", "origin/retired")
    kept = w.store.db.execute("SELECT branch, sha FROM retained").fetchall()
    hosts, _ = hygiene.scan([HOST], {"o/r": [tuple(k) for k in kept]})
    (demo,) = [b for b in hosts[HOST]["clones"][0]["branches"] if b["name"] == "demo"]
    assert not demo["kept"]


def test_setting_is_turned_back_on(w, home, monkeypatch):  # noqa: F811
    state, asked, answer = [False], [], [True]
    w.github.deletes_branches = lambda repo: state[0]
    assert "couldn't" in w.service.weekly._keep_deleting_branches("o/r")
    object.__setattr__(w.service.config, "gh_host", "admin")

    def on_host(host, *command, text=""):
        asked.append((host, command))
        return json.dumps({"delete_branch_on_merge": answer[0]})

    monkeypatch.setattr(hygiene, "on_host", on_host)
    assert "turned it back on" in w.service.weekly._keep_deleting_branches("o/r")
    assert asked[0][0] == "admin" and "repos/o/r" in asked[0][1]
    answer[0] = False
    assert "GitHub left it off" in w.service.weekly._keep_deleting_branches("o/r")
    state[0] = True
    assert w.service.weekly._keep_deleting_branches("o/r") == "" and len(asked) == 2


def test_weekly_runs_once_when_due(w, home, monkeypatch):  # noqa: F811
    now = [at("2026-12-29 17:00")]
    monkeypatch.setattr("code_review.weekly.time.time", lambda: now[0])
    w.service.weekly.run()
    assert not w.store.db.execute("SELECT * FROM checkups").fetchall()  # two days late
    now[0] = at("2027-01-03 22:01")
    w.service.weekly.run()
    now[0] += 3600
    w.service.weekly.run()
    assert [r["due"] for r in w.store.db.execute("SELECT due FROM checkups")] == ["2027-01-03"]
    assert w.store.db.execute("SELECT count(*) FROM rounds WHERE sha IS NOT NULL").fetchone()[0] == 1
    review = w.store.db.execute("SELECT id FROM reviews WHERE pr IS NULL").fetchone()[0]
    w.tick()
    w.submit(review, w.store.current_round(review)["sha"], "ok", [], [])
    w.tick()
    now[0] = at("2027-01-10 22:01")
    w.service.weekly.run()
    assert w.store.current_round(review)["number"] == 2  # again, though nothing changed


def test_page_lists_and_releases(w, home):  # noqa: F811
    from starlette.testclient import TestClient

    from code_review.web import build

    web = TestClient(build(w.service), base_url="http://127.0.0.1", follow_redirects=False)
    here = {"Origin": "http://127.0.0.1"}
    assert "Not checked yet" in web.get("/").text
    assert web.post("/checkup").status_code == 403 and not w.service.weekly.wanted
    assert web.post("/checkup", headers=here).status_code == 303
    w.service.weekly.run()
    assert "branch lost" in web.get("/").text and "away can" in web.get("/").text
    w.service.command("agt_1", "retain", "r", "demo")
    assert "Stop keeping" in web.get("/").text
    web.post("/retained/1/stop", headers=here)
    assert "Stop keeping" not in web.get("/").text


def test_a_weekly_full_review_that_fails_to_start_is_tried_again(w, home, monkeypatch):  # noqa: F811
    now, tries = [at("2027-01-03 22:01")], []
    monkeypatch.setattr("code_review.weekly.time.time", lambda: now[0])
    start = w.service.start_full

    def flaky(repo, **how):
        tries.append(repo)
        if len(tries) == 1:
            raise RuntimeError("no answer")
        return start(repo, **how)

    monkeypatch.setattr(w.service.weekly, "start_full", flaky)
    for _ in range(4):
        w.service.weekly.run()
        now[0] += 601
    assert len(tries) == 2 and w.store.db.execute("SELECT count(*) FROM checkups").fetchone()[0] == 1
    assert w.store.db.execute("SELECT count(*) FROM rounds").fetchone()[0] == 1


def test_the_weekly_run_has_its_own_channel_and_names_accepted_risks(w, home, monkeypatch):  # noqa: F811
    now = [at("2027-01-01 12:00")]
    monkeypatch.setattr("code_review.weekly.time.time", lambda: now[0])
    monkeypatch.setattr("code_review.store.time.time", lambda: now[0])
    object.__setattr__(w.service.config, "weekly_channel", "#weekly")
    w.tick()
    review = w.service.start_full("o/r")
    w.tick()
    bugs = [{**BUG, "title": title} for title in ("old one", "new one", "third")]
    w.submit(review, w.store.current_round(review)["sha"], "ok", bugs, [])
    w.tick()
    posts = w.outbox()
    assert not posts["o/r master full review 1"].get("channel")  # somebody asked for this one
    assert "accept risk r <finding> <reason>" in posts["o/r master full review 1"]["text"]
    elsewhere = full("o/r", "demo", "abc", "changes_requested", "ok", [BUG], base="master")
    assert "fixed in a PR" in elsewhere and "accept risk" not in elsewhere

    def accept(finding, reason="never happens here"):
        return w.service.command("agt_1", *parse(f"accept risk r {finding} {reason}"))

    assert "accepted risk now" in accept("cr-001") and "no open finding CR-001" in accept("CR-001")
    assert parse("accept risk r CR-001") is None
    now[0] = at("2027-01-08 12:00")
    accept("CR-002", "a @here reason")
    w.commit("master", "a.txt", "changed")
    w.tick()
    now[0] = at("2027-01-10 22:01")
    w.service.weekly.run()
    w.service.weekly.run()
    said = w.outbox()["accepted risks 2027-01-10"]
    assert said["channel"] == "#weekly" and said["people"] == ["agt_1"] and "application" not in said
    first, _, one, *old = said["text"].split("\n")
    assert first.startswith("@boss") and "2 known defects" in first and "1 of them new" in first
    assert "CR-002 (high): new one. Accepted by agt_1" in one and "@here" not in one
    assert "CR-001 (high): old one" in old[1] and "never happens" not in old[1]
    assert w.outbox()["o/r check 2027-01-10"]["channel"] == "#weekly"
    w.tick()
    prior = [{"id": i, "disposition": d, "note": "n"} for i, d in (("CR-003", "still_open"),)]
    w.submit(review, w.store.current_round(review)["sha"], "same", [], prior)
    w.tick()
    report = w.outbox()["o/r master full review 2"]
    assert report["channel"] == "#weekly" and "Accepted risks: 2, 1 of them new" in report["text"]
    assert "Open findings: 1 high" in report["text"] and "never happens here" in report["file"]
