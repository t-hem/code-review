import json
import time
from types import SimpleNamespace

import httpx
import pytest

from code_review import account
from code_review.account import Account, inspect
from code_review.commands import Commands
from code_review.config import Config, Project
from code_review.relay import parse
from code_review.service import Service
from code_review.store import Store

NOW = time.time()
TODAY = time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime(NOW))


def space(name="odd-name", state="Available", **git):
    return {"name": name, "state": state, "repository": {"full_name": "me/app"}, "git_status": git}


def run(name="test", sha="a", event="push"):
    return {"name": name, "head_sha": sha, "event": event}


def used(sku="Actions Linux", quantity=10, net=0.0):
    return {
        "date": TODAY,
        "product": "Actions",
        "sku": sku,
        "quantity": quantity,
        "unitType": "Minutes",
        "netAmount": net,
        "repositoryName": "app",
    }


@pytest.fixture
def github():
    """A GitHub account with one repository and nothing to complain about."""
    world = SimpleNamespace(spaces=[], runs=[], artifacts=[], usage=[], visibility="public", broken={})

    def answer(request):
        path = request.url.path
        assert request.method == "GET" and request.headers["authorization"] == "Bearer t"
        for part, status in world.broken.items():
            if part in path:
                return httpx.Response(status, json={})
        answers = {
            "/user": {"login": "me"},
            "/user/codespaces": {"codespaces": world.spaces},
            "/user/repos": [{"full_name": "me/app", "private": False, "visibility": world.visibility}],
            "/repos/me/app/actions/runs": {"workflow_runs": world.runs},
            "/repos/me/app/actions/artifacts": {"artifacts": world.artifacts},
        }
        if path.endswith("/billing/usage"):
            this_month = request.url.params["month"] == str(time.gmtime(NOW).tm_mon)
            return httpx.Response(200, json={"usageItems": world.usage if this_month else []})
        return httpx.Response(200, json=answers[path])

    world.account = Account("t", transport=httpx.MockTransport(answer))
    world.look = lambda **o: inspect(
        world.account, NOW, 14, **{"minutes": 500, "scheduled": set(), "kept": set()} | o
    )
    return world


@pytest.fixture
def service(github, tmp_path):
    store = Store(str(tmp_path / "t.db"))
    config = Config("7", [Project("me/app", "App")], data=tmp_path)
    made = Service(config, store, None, None, None, github.account)

    def hour(later=0):
        made.account_watch._next = 0
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("code_review.account_watch.time.time", lambda: NOW + later)
            made.account_watch.look()
        return [
            json.loads(r["payload"])["text"] for r in store.db.execute("SELECT * FROM outbox ORDER BY rowid")
        ]

    made.hour = hour
    made.command = Commands(config, store, None, made.weekly, made.account_watch).run
    return made


def test_a_healthy_account_has_nothing_to_report(github):
    github.usage = [used(), used("Actions Linux 2-core")]
    github.runs = [run(sha=str(i)) for i in range(50)]
    assert github.look() == []


def test_codespaces_use_without_a_codespace_is_reported(github):
    github.usage = [used("Codespaces storage") | {"product": "codespaces", "unitType": "GigabyteMonths"}]
    (line,) = github.look()
    assert "app today, but lists no codespace" in line
    github.usage[0]["date"] = "2020-01-01T00:00:00Z"
    assert github.look() == []
    github.usage[0]["date"], github.spaces = TODAY, [space()]
    assert github.look(kept={"odd-name"}) == []
    github.broken = {"/user/codespaces": 403}
    (line,) = github.look()
    assert "Codespaces could not be checked" in line


def test_the_weekly_report(github):
    github.spaces = [
        space("a", "Shutdown", has_uncommitted_changes=True),
        space("b", "Deleted"),
        space("c", "New"),
    ]
    github.usage = [used(quantity=600), used("Actions Linux 8-core", 5, net=0.11)]
    github.runs = [run(sha=str(i), event=e) for i in range(5) for e in ("push", "pull_request")]
    github.runs += [run("nightly", event="schedule"), run("backup", event="schedule")]
    old = {"expired": False, "created_at": "2020-01-01T00:00:00Z", "size_in_bytes": 2_000_000}
    github.artifacts = [old, old | {"expired": True}, old | {"created_at": TODAY}]
    lines = github.look(scheduled={"me/app: backup"})
    for i, words in enumerate(
        (
            "`a` of me/app is stopped",
            "`c` of me/app is running",
            "charged $0.11",
            "605 minutes",
            "8-core, 5 minutes",
        )
    ):
        assert words in lines[i]
    assert "uncommitted" in lines[0] and "`nightly`" in lines[5] and "5 times" in lines[6]
    assert "1 workflow artifacts" in lines[7] and len(lines) == 8
    assert not any("`a`" in line for line in github.look(kept={"a"}))


def test_what_could_not_be_checked_is_said_and_stops_nothing_else(github):
    github.broken = {"/codespaces": 403, "/billing": 404, "/artifacts": 500}
    lines = github.look()
    assert [line.split(":")[0] for line in lines] == ["Incomplete"] * 3
    assert "expired or lack" in lines[0] and "billing" in lines[1] and "me/app" in lines[2]


def test_a_running_codespace_is_reported_at_once_and_then_daily(github, service):
    github.spaces = [space("x", has_unpushed_changes=True), space("y", "Shutdown")]
    assert len(service.hour()) == 1 and len(service.hour(3600)) == 1
    said = service.hour(25 * 3600)
    assert len(said) == 2 and "`x`" in said[0] and "unpushed" in said[0]
    github.spaces = [space("x", "Shutdown")]
    service.hour(26 * 3600)
    github.spaces = [space("x")]
    assert len(service.hour(27 * 3600)) == 3


def test_a_kept_codespace_is_left_alone_until_its_time_is_up(github, service):
    github.spaces = [space("x-1")]
    assert parse("retain codespace x-1 14") == ("retain", "codespace", "x-1 14")
    assert "won't warn" in service.command("agt_1", *parse("retain codespace x-1 14"))
    assert "no codespace" in service.command("agt_1", "retain", "codespace", "typo 14")
    for wrong in ("retain codespace x-1", "retain codespace 14", "retain codespace x-1 soon"):
        found = parse(wrong)
        assert found is None or "how many days" in service.command("agt_1", *found)
    assert "1 to 90" in service.command("agt_1", "retain", "codespace", "x-1 900")
    assert not service.hour(13 * account.DAY) and len(service.hour(15 * account.DAY)) == 1


def test_a_changed_visibility_is_reported_once(github, service):
    github.visibility = "private"
    assert not service.hour()
    github.visibility = "public"
    assert "from private to public" in service.hour(3600)[0] and len(service.hour(7200)) == 1


def test_an_account_that_stays_out_of_reach_is_reported_once(github, service):
    github.broken = {"/codespaces": 401}
    assert not service.hour() and len(service.hour(4 * 3600)) == 1 and len(service.hour(5 * 3600)) == 1
    github.broken = {}
    service.hour(6 * 3600)
    github.broken = {"/codespaces": 401}
    assert len(service.hour(7 * 3600)) == 1


def test_the_weekly_check_includes_the_account(github, service):
    github.spaces = [space("x", "Shutdown")]
    service.account_watch.report("2027-01-03")
    row = service.store.db.execute("SELECT payload FROM outbox").fetchone()
    assert "Weekly check of the GitHub account" in row["payload"] and "Code Review" in row["payload"]
