"""What holds a merge, and how an author settles it without a push."""

import pytest
from test_service import BUG, w  # noqa: F401

from code_review.origin import EXTERNAL
from code_review.relay import parse
from code_review.store import Refused

MEDIUM = {**BUG, "severity": "medium", "kind": "quality", "title": "patched again"}


def ask(w, line, agent="agt_1"):  # noqa: F811
    return w.service.command(agent, *parse(line))


def reviewed(w, *findings):  # noqa: F811
    sha = w.commit("fix", "b.txt", "x\n")
    w.github.add(1, "fix")
    ask(w, "register r#1")
    w.tick()
    w.submit(1, sha, "s", list(findings), [])
    w.tick()
    return sha


def test_an_explanation_is_judged_on_the_same_commit(w):  # noqa: F811
    sha = reviewed(w, BUG, MEDIUM, {**BUG, "severity": "low"})
    said = w.outbox()["o/r#1 r1"]["text"]
    assert "CR-001 (high), CR-002 (medium quality)." in said and "later r#1" in said and not w.github.merges
    assert "needs no answer" in ask(w, "explain r#1 CR-003 why not")
    assert "can't wait" in ask(w, "later r#1 CR-001 next week")
    assert "no open finding CR-009" in ask(w, "explain r#1 CR-009 x")
    assert "still need a fix or an answer: CR-002" in ask(w, "explain r#1 cr-001 it is on purpose")
    w.tick()
    assert w.store.current_round(1)["number"] == 1
    assert "reviewer now judges" in ask(w, "Explain r #1 CR-002 the other way is slower")
    assert "wait for it" in ask(w, "explain r#1 CR-002 again")
    w.tick()
    round_ = w.store.current_round(1)
    assert (round_["number"], round_["sha"], round_["state"]) == (2, sha, "reviewing")
    assert "The author answered" in w.board.said and w.github.checks == [sha, sha]
    told = {f["id"]: f["answers"] for f in w.store.open_findings(1)}
    assert told == {"CR-001": ["it is on purpose"], "CR-002": ["the other way is slower"], "CR-003": []}
    prior = [("CR-001", "withdrawn"), ("CR-002", "still_open"), ("CR-003", "still_open")]
    prior = [{"id": i, "disposition": d, "note": f"note {i}"} for i, d in prior]
    w.submit(1, sha, "s", [], prior)
    w.tick()
    assert w.store.unanswered(1) == ["CR-002"] and not w.github.merges  # the old answer doesn't count again
    report = w.outbox()["o/r#1 r2"]
    assert "Still open because:** note CR-002" in report["file"] and "CR-001" not in report["text"]


def test_later_needs_no_reviewer_and_moves_to_the_full_review(w):  # noqa: F811
    sha = reviewed(w, MEDIUM)
    assert "Only the author" in ask(w, "later r#1 CR-001 x", "agt_2")
    assert "Nothing holds" in ask(w, "later r#1 CR-001 needs its own PR")
    assert w.store.open_findings(1) == [] and [f["title"] for f in w.store.left_for_later(1)] == [
        "patched again"
    ]
    w.tick()
    assert w.github.merges == [(1, sha)] and w.board.launches == 1
    assert "in the project's full review, as CR-001" in w.outbox()["o/r#1 merged"]["text"]
    whole = w.store.db.execute("SELECT * FROM reviews WHERE pr IS NULL").fetchone()
    (found,) = w.store.open_findings(whole["id"])
    assert found["kind"] == "quality" and "Left for later in #1: needs its own PR" in found["evidence"]
    assert w.store.carry_over(1, "o/r", "master") == []

    from starlette.testclient import TestClient

    from code_review.web import build

    web = TestClient(build(w.service), base_url="http://127.0.0.1")
    assert "Not reviewed yet" in web.get("/").text
    assert "left for later: needs its own PR" in web.get("/reviews/1").text
    assert w.service.start_full("o/r") == whole["id"]
    with pytest.raises(Refused, match="CR-001"):
        w.submit(whole["id"], w.store.current_round(whole["id"])["sha"], "s", [], [])


def test_explained_and_left_for_later_together(w):  # noqa: F811
    reviewed(w, MEDIUM, MEDIUM)
    ask(w, "explain r#1 CR-001 because")
    assert "reviewer now judges" in ask(w, "later r#1 CR-002 soon")
    assert w.store.current_round(1)["state"] == "reviewing"


def test_a_push_also_settles_and_carries_the_answers(w):  # noqa: F811
    reviewed(w, BUG, MEDIUM)
    ask(w, "explain r#1 CR-002 because")
    new = w.commit("fix", "b.txt", "fixed\n")
    w.tick()
    assert w.store.current_round(1)["sha"] == new
    assert w.store.open_findings(1)[1]["answers"] == ["because"]


def test_too_many_rounds_stop_explanations_but_not_later(w):  # noqa: F811
    sha = reviewed(w, MEDIUM)
    for _ in range(5):
        ask(w, "explain r#1 CR-001 trust me")
        w.submit(1, sha, "s", [], [{"id": "CR-001", "disposition": "still_open", "note": "n"}])
        w.tick()
    assert "waits for boss" in ask(w, "explain r#1 CR-001 trust me")
    assert "Nothing holds" in ask(w, "later r#1 CR-001 fine")


def test_medium_holds_only_our_own_pull_requests(w):  # noqa: F811
    stranger = w.store.create_review("o/r", 7, EXTERNAL)
    w.store.start_round(stranger, "a")
    assert w.store.submit(stranger, 1, "a", "s", [MEDIUM], [])["verdict"] == "clear"
    full = w.store.start_full("o/r", "master", "b")
    assert w.store.submit(full, 1, "b", "s", [MEDIUM], [])["verdict"] == "clear"
    assert "not reviewing" in ask(w, "explain r#7 CR-001 x")


def test_a_retried_full_review_keeps_its_focus_and_channel(w):  # noqa: F811
    full = w.store.start_full("o/r", "master", "b", "the parser", weekly=True)
    w.store.db.execute("UPDATE rounds SET state='failed'")
    assert w.store.retry_failed(full)
    now = w.store.current_round(full)
    assert (now["number"], now["state"], now["focus"], now["weekly"]) == (2, "reviewing", "the parser", 1)
