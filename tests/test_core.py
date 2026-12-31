import pathlib
import sqlite3

import httpx
import pytest

from code_review.config import load
from code_review.origin import EXTERNAL, OURS, origin
from code_review.store import FIRST, STEPS, Refused, Store, migrate
from code_review.switchboard import Busy, Switchboard, Unknown

HIGH = {"severity": "high", "title": "t", "location": "a.py:1", "evidence": "e", "impact": "i", "fix": "f"}
LOW = {**HIGH, "severity": "low"}


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "t.db"))


def pr(login="me-too", head=1, base=1):
    return {"user": {"login": login}, "head": {"repo": {"id": head}}, "base": {"repo": {"id": base}}}


def test_origin():
    trusted = {"Me-Too"}
    assert origin(pr(), trusted) == OURS
    assert origin(pr("stranger"), trusted) == EXTERNAL
    assert origin(pr(head=2), trusted) == EXTERNAL
    assert origin({**pr(), "head": {"repo": None}}, trusted) == EXTERNAL
    assert origin(pr(head=None, base=None), trusted) == EXTERNAL
    assert origin({}, trusted) == EXTERNAL


def test_external_never_merges(store):
    review = store.create_review("r", 1, EXTERNAL)
    for number, sha in enumerate(("a", "b"), 1):
        store.start_round(review, sha)
        assert store.submit(review, number, sha, "fine", [], [])["verdict"] == "clear"
        assert not store.may_merge(review, sha)
    with pytest.raises(sqlite3.IntegrityError):
        store.db.execute("UPDATE reviews SET origin='ours'")


def test_fix_keeps_the_finding_id(store):
    review = store.create_review("r", 1, OURS)
    store.start_round(review, "a")
    first = store.submit(review, 1, "a", "s", [HIGH, LOW], [])
    assert first["verdict"] == "changes_requested" and first["new"] == ["CR-001", "CR-002"]
    assert not store.may_merge(review, "a")
    assert store.start_round(review, "b") == 2
    with pytest.raises(Refused, match="CR-001, CR-002"):
        store.submit(review, 2, "b", "s", [], [])
    prior = [
        {"id": "CR-001", "disposition": "resolved", "note": "n"},
        {"id": "CR-002", "disposition": "still_open", "note": "n"},
    ]
    assert store.submit(review, 2, "b", "s", [], prior)["verdict"] == "clear"
    assert [f["id"] for f in store.open_findings(review)] == ["CR-002"]
    assert (
        store.may_merge(review, "b") and not store.may_merge(review, "a") and not store.may_merge(review, "c")
    )


def test_push_during_review(store):
    review = store.create_review("r", 1, OURS)
    store.start_round(review, "a")
    store.start_round(review, "b")
    with pytest.raises(Refused, match="replaced"):
        store.submit(review, 1, "a", "s", [], [])
    assert not store.may_merge(review, "a") and not store.may_merge(review, "b")


def test_new_push_after_clear_needs_review(store):
    review = store.create_review("r", 1, OURS)
    store.start_round(review, "a")
    store.submit(review, 1, "a", "s", [], [])
    store.start_round(review, "b")
    assert not store.may_merge(review, "a") and not store.may_merge(review, "b")


def test_repeats(store):
    review = store.create_review("r", 1, OURS)
    assert store.start_round(review, "a") == store.start_round(review, "a") == 1
    assert store.submit(review, 1, "a", "s", [HIGH], []) == store.submit(review, 1, "a", "s", [HIGH], [])
    with pytest.raises(Refused, match="different"):
        store.submit(review, 1, "a", "s", [], [])


def test_a_late_repeat_does_not_answer_a_new_round_on_the_same_commit(store):
    review = store.create_review("r", 1, OURS)
    store.start_round(review, "a", "base")
    first = store.submit(review, 1, "a", "s", [], [])
    store.start_round(review, "a", "newer base", again=True)
    assert store.submit(review, 1, "a", "s", [], []) == first
    assert store.current_round(review)["state"] == "reviewing" and not store.may_merge(review, "a")
    with pytest.raises(Refused, match="round 2 is about a"):
        store.submit(review, 2, "b", "s", [], [])
    with pytest.raises(Refused, match="no round 3"):
        store.submit(review, 3, "a", "s", [], [])
    assert store.submit(review, 2, "a", "s", [], [])["round"] == 2 and store.may_merge(review, "a")


def test_manual_review_never_merges(store):
    review = store.create_review("r", None, OURS)
    store.start_round(review, "a")
    store.submit(review, 1, "a", "s", [], [])
    assert not store.may_merge(review, "a")


def client(status, body, headers=None):
    handler = httpx.MockTransport(lambda request: httpx.Response(status, json=body, headers=headers))
    return Switchboard("http://x", "k", transport=handler)


def test_switchboard_launch():
    assert client(201, {"id": "t", "sessionId": "s"}).launch(harness="vibe")["id"] == "t"
    duplicate = client(409, {"detail": {"taskId": "t", "sessionId": None}}).launch()
    assert duplicate == {"id": "t", "sessionId": None, "duplicate": True}
    with pytest.raises(Busy) as busy:
        client(429, {}, {"Retry-After": "7"}).launch()
    assert busy.value.retry_after == 7
    with pytest.raises(Unknown) as unknown:
        client(502, {"id": "t"}).launch()
    assert unknown.value.task == "t"


def test_switchboard_task_that_is_gone():
    gone = httpx.MockTransport(lambda request: httpx.Response(404))
    board = Switchboard("http://s", "k", transport=gone)
    assert board.task("t") is None
    board.stop("t")
    broken = Switchboard("http://s", "k", transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    for call in (broken.task, broken.stop):
        with pytest.raises(httpx.HTTPStatusError):
            call("t")


def test_repositories_beside_the_code_are_checked_at_the_start(tmp_path):
    for name in ("a/lib", "b/lib", "c/code"):
        (tmp_path / name / ".git").mkdir(parents=True)

    def start(*beside):
        paths = [str(tmp_path / b) for b in beside]
        config = tmp_path / "config.toml"
        project = f'[[project]]\nrepo = "o/r"\napplication = "R"\nbeside = {paths}\n'
        config.write_text(f'app_id = 1\nowner = "boss"\n{project}')
        return load(config)

    assert start("a/lib").projects[0].beside
    for wrong in (("a/lib", "b/lib"), ("c/code",)):
        with pytest.raises(ValueError, match="different names"):
            start(*wrong)
    with pytest.raises(ValueError, match="no git repository"):
        start("d")


def version(db):
    return db.execute("PRAGMA user_version").fetchone()[0]


def test_a_database_from_before_the_numbering_keeps_its_rows(tmp_path):
    path = str(tmp_path / "t.db")
    with sqlite3.connect(path) as old:
        old.executescript(FIRST)
        old.execute("INSERT INTO reviews(repo,pr,origin,created) VALUES('r',1,'ours',0)")
    old.close()
    db = Store(path).db
    assert version(db) == len(STEPS) and db.execute("SELECT count(*) FROM reviews").fetchone()[0] == 1
    assert version(Store(path).db) == len(STEPS)


def test_a_migration_happens_completely_or_not_at_all(store):
    known = version(store.db)
    good = "CREATE TABLE one(a);\nCREATE TRIGGER t AFTER INSERT ON one BEGIN\n  SELECT 1;\nEND;"
    with pytest.raises(sqlite3.OperationalError):
        migrate(store.db, [*STEPS, good, "CREATE TABLE two(a);\nCREATE TABLE one(a);"])
    tables = {r["name"] for r in store.db.execute("SELECT name FROM sqlite_master")}
    assert version(store.db) == known + 1 and {"one", "t"} <= tables and "two" not in tables
    with pytest.raises(RuntimeError, match="knows only"):
        migrate(store.db, STEPS)


def test_the_config_needs_an_owner(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("app_id = 7\n")
    with pytest.raises(ValueError, match="owner"):
        load(path)
    path.write_text('app_id = 7\nowner = "boss"\n')
    assert load(path).owner == "boss"


def test_the_example_config_is_valid():
    example = load(pathlib.Path(__file__).parent.parent / "config.example.toml")
    assert example.owner and not example.projects[0].public


def test_an_accepted_risk_needs_no_answer_but_can_be_resolved(store):
    def prior(*pairs):
        return [{"id": i, "disposition": d, "note": "n"} for i, d in pairs]

    review = store.start_full("r", "master", "a")
    store.submit(review, 1, "a", "s", [HIGH, LOW, HIGH], [])
    assert store.accept_risk(review, 1, "agt_1", "why") and not store.accept_risk(review, 1, "agt_1", "why")
    assert store.accept_risk(review, 2, "agt_1", "why") and not store.accept_risk(review, 9, "agt_1", "why")
    assert [r["id"] for r in store.accepted("r")] == ["CR-001", "CR-002"] and not store.accepted("other")
    store.start_round(review, "b")
    for wrong in ((), (("CR-003", "resolved"), *[("CR-001", "resolved")] * 2)):
        with pytest.raises(Refused, match="disposition: CR-003"):
            store.submit(review, 2, "b", "s", [], prior(*wrong))
    given = prior(("CR-003", "resolved"), ("CR-001", "resolved"), ("CR-002", "still_open"))
    assert store.submit(review, 2, "b", "s", [], given)["verdict"] == "clear"
    (left,) = store.accepted("r")
    assert left["id"] == "CR-002" and store.reopen_risk(left["finding"])
    assert not store.reopen_risk(left["finding"]) and [f["id"] for f in store.open_findings(review)] == [
        "CR-002"
    ]
