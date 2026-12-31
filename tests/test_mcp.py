import json

from starlette.testclient import TestClient

from code_review.origin import EXTERNAL, OURS
from code_review.reviewer_mcp import PAGE, build_app, page
from code_review.store import Store


def test_token_decides_the_review(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    first, second = store.create_review("r", 1, OURS), store.create_review("r", 2, OURS)
    store.start_round(first, "a")
    store.start_round(second, "b")
    for token, review in (("one", first), ("two", second)):
        store.add_session(review, token)
    store.end_session(store.add_session(first, "old"))
    bug = {k: "t" for k in ("title", "location", "evidence", "impact", "fix")} | {"severity": "low"}
    full, stranger = store.start_full("r", "master", "c"), store.create_review("r", 3, EXTERNAL)
    store.submit(full, 1, "c", "s", [bug], [])
    store.accept_risk(full, 1, "agt_1", "why")
    store.start_round(stranger, "d")
    store.add_session(full, "whole")
    store.add_session(stranger, "stranger")
    app = build_app(store, 7810)

    with TestClient(app, base_url="http://127.0.0.1:7810") as http:

        def call(token, name, **arguments):
            headers = {"Accept": "application/json, text/event-stream"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            body = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
            result = http.post("/mcp", json=body, headers=headers).json()["result"]
            text = result["content"][0]["text"]
            return result.get("isError", False), text

        assert http.get("/mcp", headers={"Accept": "text/event-stream"}).status_code == 405
        error, text = call("one", "get_review_context")
        assert not error and json.loads(text)["sha"] == "a"
        assert json.loads(call("two", "get_review_context")[1])["sha"] == "b"
        known = json.loads(call("one", "get_review_context")[1])["accepted_risks"]
        assert [(k["title"], k["reason"], "id" in k) for k in known] == [("t", "why", False)]
        (known,) = json.loads(call("whole", "get_review_context")[1])["accepted_risks"]
        assert known["id"] == "CR-001"
        assert json.loads(call("stranger", "get_review_context")[1])["accepted_risks"] == []
        for bad in (None, "", "three", "old"):
            assert call(bad, "get_review_context")[0]
        error, text = call("one", "submit_review", round=1, sha="b", summary="s", findings=[], prior=[])
        assert error and "round 1 is about a" in text
        error, text = call("one", "submit_review", sha="a", summary="s", findings=[], prior=[])
        assert error and "round" in text
        error, text = call("one", "submit_review", round=1, sha="a", summary="s", findings=[], prior=[])
        assert not error and json.loads(text)["verdict"] == "clear"
    assert store.may_merge(first, "a") and not store.may_merge(second, "b")


def test_long_text_comes_in_pages():
    text = "\n".join(f"{n} " + "x" * 100 for n in range(1, 2001))
    first = page(text, 1)
    assert len(first) <= PAGE + 100 and first.startswith("1 x")
    start = int(first.rsplit("start=", 1)[1].rstrip("]"))
    assert page(text, start).startswith(f"{start} x")
    assert page("", 1) == page("a", 9) == "[nothing]"
    assert page("y" * 200_000, 1).endswith("[line cut]")
