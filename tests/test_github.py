import json
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from code_review.github import GitHub, NotMergeable

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
).decode()


class Fake:
    def __init__(self, routes):
        self.routes, self.seen = routes, []

    def __call__(self, request):
        path = request.url.path
        self.seen.append((request.method, path, json.loads(request.content or "null")))
        if path.endswith("/installation") or path.startswith("/app/"):
            token = request.headers["Authorization"].removeprefix("Bearer ")
            assert jwt.decode(token, KEY.public_key(), algorithms=["RS256"])["iss"] == "7"
            if path.startswith("/app/"):
                expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
                return httpx.Response(201, json={"token": "inst", "expires_at": expires})
            return httpx.Response(200, json={"id": 5})
        assert request.headers["Authorization"] == "Bearer inst"
        status, body = self.routes[request.method, path.removeprefix("/repos/o/r")]
        return httpx.Response(status, json=body(request) if callable(body) else body)


def github(routes):
    fake = Fake(routes)
    return GitHub("7", PEM, transport=httpx.MockTransport(fake)), fake


def test_token_is_for_one_repository_and_reused():
    api, fake = github({("GET", "/pulls/1"): (200, {"number": 1})})
    assert api.pull("o/r", 1)["number"] == api.pull("o/r", 1)["number"] == 1
    asked = [body for method, path, body in fake.seen if path.startswith("/app/")]
    assert asked == [{"repositories": ["r"]}]


def test_pages():
    def page(request):
        first = request.url.params["page"] == "1"
        return [{"number": n} for n in (range(100) if first else [100])]

    api, _ = github({("GET", "/pulls"): (200, page)})
    assert len(api.pulls("o/r")) == 101


def test_merge_names_the_reviewed_commit():
    api, fake = github({("PUT", "/pulls/1/merge"): (200, {"sha": "m"})})
    assert api.merge("o/r", 1, "abc") == "m"
    assert fake.seen[-1][2] == {"sha": "abc", "merge_method": "merge"}


@pytest.mark.parametrize("status", [405, 409, 422])
def test_merge_refused(status):
    api, _ = github({("PUT", "/pulls/1/merge"): (status, {"message": "Head branch was modified"})})
    with pytest.raises(NotMergeable, match="modified"):
        api.merge("o/r", 1, "abc")


NO_STATUS = (200, {"total_count": 0, "state": "pending"})


@pytest.mark.parametrize(
    ("runs", "status", "expected"),
    [
        ([], NO_STATUS, True),
        ([{"name": "test", "conclusion": "success"}], NO_STATUS, True),
        ([{"name": "test", "conclusion": None}], NO_STATUS, False),
        ([{"name": "test", "conclusion": "failure"}], NO_STATUS, False),
        ([{"name": "code-review", "conclusion": None, "app": {"id": 7}}], NO_STATUS, True),
        ([{"name": "code-review", "conclusion": None, "app": {"id": 8}}], NO_STATUS, False),
        ([], (200, {"total_count": 1, "state": "pending"}), False),
    ],
)
def test_other_checks(runs, status, expected):
    routes = {
        ("GET", "/commits/a/check-runs"): (200, {"check_runs": runs}),
        ("GET", "/commits/a/status"): status,
    }
    assert github(routes)[0].others_pass("o/r", "a") is expected


def test_only_our_own_comment_counts():
    comments = [
        {"id": 1, "body": "<!-- k -->", "performed_via_github_app": None},
        {"id": 2, "body": "<!-- k -->", "performed_via_github_app": {"id": 7}},
    ]
    api, _ = github({("GET", "/issues/1/comments"): (200, comments)})
    assert api.find_comment("o/r", 1, "<!-- k -->") == 2
    assert api.find_comment("o/r", 1, "<!-- other -->") is None


@pytest.mark.parametrize(
    ("passed", "conclusion"), [(True, "success"), (False, "failure"), (None, "cancelled")]
)
def test_how_a_check_ends(passed, conclusion):
    api, fake = github({("PATCH", "/check-runs/3"): (200, {})})
    api.finish_check("o/r", 3, passed, "t", "s")
    assert fake.seen[-1][2]["conclusion"] == conclusion and fake.seen[-1][2]["status"] == "completed"
