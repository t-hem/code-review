import dataclasses

import pytest
from starlette.testclient import TestClient
from test_service import BUG, fail_rounds, w  # noqa: F401 - a fixture

from code_review.web import build

HERE = {"origin": "http://localhost"}


@pytest.fixture
def web(w):  # noqa: F811
    with TestClient(build(w.service), base_url="http://localhost", follow_redirects=False) as client:
        client.w = w
        yield client


def test_pages(web):
    w = web.w  # noqa: F811
    assert "No reviews yet" in web.get("/").text
    sha = w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    w.submit(1, sha, "<script>x</script>", [{**BUG, "title": "<img src=x>", "evidence": "<b>e</b>"}], [])
    w.tick()
    assert "Changes requested" in web.get("/").text
    detail = web.get("/reviews/1")
    assert "CR-001" in detail.text and "&lt;img src=x&gt;" in detail.text
    assert not any(bad in detail.text for bad in ("<script>", "<img", "<b>e"))
    assert "default-src 'none'" in detail.headers["content-security-policy"]
    assert web.get("/reviews/9").status_code == 404


def test_retry_only_a_failed_round(web):
    w = web.w  # noqa: F811
    sha = w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    assert web.post("/reviews/1/retry", headers=HERE).status_code == 409
    assert w.store.current_round(1)["number"] == 1
    w.store.db.execute("UPDATE rounds SET state='failed'")
    assert "Try again" in web.get("/reviews/1").text
    for headers in ({}, {"origin": "https://elsewhere.example"}, {"origin": "null"}):
        assert web.post("/reviews/1/retry", headers=headers).status_code == 403
    assert web.post("/reviews/1/retry", headers=HERE).status_code == 303
    assert w.store.current_round(1)["number"] == 2
    w.tick()
    w.submit(1, sha, "ok", [], [])
    w.tick()
    assert len(w.github.merges) == 1


def test_accept_an_incident(web):
    w = web.w  # noqa: F811
    w.tick()
    w.commit("master", "a.txt", "direct")
    w.tick()
    assert "skipped review" in web.get("/").text
    assert web.post("/incidents/1/accept").status_code == 403
    assert web.post("/incidents/1/accept", headers=HERE).status_code == 303
    assert web.post("/incidents/1/accept", headers=HERE).status_code == 409
    assert "skipped review" not in web.get("/").text


def test_only_under_its_own_name(web):
    assert web.get("/", headers={"host": "attacker.example:7811"}).status_code == 400


def test_project_rules_reach_the_reviewer(web):
    w = web.w  # noqa: F811
    project = w.service.config.projects[0]
    w.service.config.projects[0] = dataclasses.replace(project, rules="Never touch {data}/.")
    w.commit("fix", "b.txt", "1")
    w.github.add(1, "fix")
    w.tick()
    assert "Never touch {data}/." in w.board.tasks["t0"]["prompt"]


def test_allow_more_rounds(web):
    w = web.w  # noqa: F811
    assert web.post("/reviews/1/continue", headers=HERE).status_code == 409
    fail_rounds(w, 1, 6)
    assert "Paused after too many rounds" in web.get("/").text
    assert "Allow more rounds" in web.get("/reviews/1").text
    assert web.post("/reviews/1/continue").status_code == 403
    assert web.post("/reviews/1/continue", headers=HERE).status_code == 303
    assert "Allow more rounds" not in web.get("/reviews/1").text


def test_someone_elses_pr_shows_its_state(web):
    w = web.w  # noqa: F811
    review = w.store.create_review("o/r", 5, "external")
    assert "Waiting (someone else" in web.get("/").text
    w.store.start_round(review, "a" * 40)
    w.submit(review, "a" * 40, "ok", [], [])
    assert "(someone else" in web.get("/").text and "Waiting (someone" not in web.get("/").text


def test_start_full_review(web):
    w = web.w  # noqa: F811
    w.tick()
    form = {"repo": "o/r", "branch": "", "focus": "<b>x</b> & y"}
    assert web.post("/full", data=form).status_code == 403
    done = web.post("/full", data=form, headers=HERE)
    assert done.status_code == 303 and done.headers["location"] == "/reviews/1"
    assert w.store.current_round(1)["focus"] == "<b>x</b> & y"
    assert "&lt;b&gt;x&lt;/b&gt; &amp; y" in web.get("/reviews/1").text
    assert web.post("/full", content=iter([b"x" * 30_000] * 2), headers=HERE).status_code == 413
    assert web.post("/full", data=form, headers=HERE).status_code == 409
    assert web.post("/full", data=form | {"branch": "<i>"}, headers=HERE).status_code == 409
    for path in ("/", "/reviews/1"):
        assert "o/r master, full review" in web.get(path).text and "/pull/" not in web.get(path).text


def test_an_accepted_risk_can_be_reopened(web):
    store = web.w.store
    review = store.start_full("o/r", "master", "a")
    store.submit(review, 1, "a", "s", [BUG], [])
    assert "Accepted risks" not in web.get("/").text
    store.accept_risk(review, 1, "agt_1", "<b>why</b>")
    assert "&lt;b&gt;why" in web.get("/").text and "accepted" in web.get(f"/reviews/{review}").text
    assert web.post("/risks/1/reopen").status_code == 403 and store.accepted("o/r")
    assert web.post("/risks/1/reopen", headers=HERE).status_code == 303 and not store.accepted("o/r")
    assert web.post("/risks/1/reopen", headers=HERE).status_code == 409
