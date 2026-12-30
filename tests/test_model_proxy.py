import http.client
import http.server
import json
import socket
import ssl
import threading
import time
from types import SimpleNamespace

import pytest

from code_review.model_proxy import AT_ONCE, HOST, PATH, NoLogin, Proxy, certificate, listen


class Login:
    def __init__(self):
        self.token, self.error = "real-1", None

    def get(self):
        if self.error:
            raise NoLogin(self.error)
        return SimpleNamespace(headers={"Authorization": f"Bearer {self.token}", "x-workspace": "ours"})

    def renew(self, refused):
        assert refused.headers["Authorization"] == "Bearer real-1"
        self.token = "real-2"
        return self.get()


@pytest.fixture
def world(tmp_path):
    """A model host that notes what it gets, and a proxy in front of it."""
    got, accepts, gate = [], {"real-1", "real-2"}, threading.Event()
    gate.set()

    class Model(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            got.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            ok = self.headers["Authorization"].removeprefix("Bearer ") in accepts
            self.send_response(200 if ok else 401)
            self.send_header("Set-Cookie", "a=b")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for piece in (b"data: one\n\n", b"data: two\n\n"):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
                self.wfile.flush()
                gate.wait(5)
                if b"cut" in body:
                    self.close_connection = True
                    return
            self.wfile.write(b"0\r\n\r\n")

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Model)
    server.handle_error = lambda *_: None  # the proxy hangs up on a refusal
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    private, shared = tmp_path / "private", tmp_path / "shared"
    private.mkdir()
    shared.mkdir()
    login, said = Login(), []
    proxy = Proxy(
        login,
        certificate(private, shared),
        ["glm"],
        requests=3,
        megabytes=1,
        connect=lambda: http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5),
        say=said.append,
    )
    listener = listen(shared)
    threading.Thread(target=proxy.serve, args=(listener,), daemon=True).start()
    yield SimpleNamespace(
        got=got,
        accepts=accepts,
        gate=gate,
        login=login,
        said=said,
        private=private,
        shared=shared,
        proxy=proxy,
    )
    server.shutdown()
    listener.close()


def connect(world, target=f"{HOST}:443"):
    raw = socket.socket(socket.AF_UNIX)
    raw.settimeout(5)
    raw.connect(str(world.shared / "proxy.sock"))
    raw.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    return raw, raw.recv(1000)


def ask(world, method="POST", path=PATH, body=None, headers=None, stream=False):
    raw, answer = connect(world)
    assert answer.startswith(b"HTTP/1.1 200")
    context = ssl.create_default_context(cafile=str(world.shared / "ca.pem"))
    connection = http.client.HTTPConnection(HOST)
    connection.sock = context.wrap_socket(raw, server_hostname=HOST)
    if not isinstance(body, bytes):
        body = json.dumps({"model": "glm"} if body is None else body)
    connection.request(method, path, body, {"Authorization": "Bearer dummy", **(headers or {})})
    answer = connection.getresponse()
    return answer if stream else (answer.status, answer.read(), dict(answer.getheaders()))


def test_adds_the_login_and_passes_little_else(world):
    status, text, headers = ask(world, headers={"X-Workspace": "theirs", "Cookie": "c", "User-Agent": "vibe"})
    assert (status, text) == (200, b"data: one\n\ndata: two\n\n") and "Set-Cookie" not in headers
    path, sent, body = world.got[0]
    assert path == PATH and sent["authorization"] == "Bearer real-1" and json.loads(body) == {"model": "glm"}
    assert sent["x-workspace"] == "ours" and sent["user-agent"] == "vibe" and "cookie" not in sent


def test_an_answer_arrives_as_it_is_written(world):
    world.gate.clear()
    answer = ask(world, stream=True)
    assert answer.read1(100) == b"data: one\n\n"  # while the model hasn't written the rest
    world.gate.set()
    assert answer.read() == b"data: two\n\n"


@pytest.mark.parametrize(
    "target", ["example.com:443", f"{HOST}:80", "127.0.0.1:7788", f"{HOST}.example.com:443"]
)
def test_refuses_other_hosts(world, target):
    assert connect(world, target)[1].startswith(b"HTTP/1.1 403") and not world.got


@pytest.mark.parametrize(
    "asked",
    [
        {"method": "GET"},
        {"path": "/v1/users/me"},
        {"path": PATH + "/../files"},
        {"body": {"model": "dearer"}},
        {"body": {"model": "glm", "n": 50}},
        {"body": ["glm"]},
        {"body": {}},
    ],
)
def test_refuses_other_requests(world, asked):
    assert ask(world, **asked)[0] == 403 and not world.got


def test_an_answer_that_breaks_off_is_not_taken_for_a_whole_one(world):
    with pytest.raises((http.client.IncompleteRead, OSError)):
        ask(world, body={"model": "glm", "text": "cut"})
    for _ in range(100):
        if world.said:
            break
        time.sleep(0.01)
    assert "broke off" in world.said[0]


def test_a_host_that_is_away_gives_a_clear_answer(world):
    world.proxy.connect = lambda: http.client.HTTPConnection("127.0.0.1", 9, timeout=1)
    assert ask(world)[0] == 502 and "doesn't answer" in world.said[0]


def test_a_reviewer_that_hangs_up_is_no_news(world):
    connect(world)[0].close()
    assert ask(world)[0] == 200 and not world.said


def test_what_was_checked_is_what_goes_out(world):
    raw = '{"model": "dearer", "model": "glm"}'
    connection_body = json.loads(raw)
    assert ask(world, body=connection_body)[0] == 200
    assert world.proxy._checked(raw.encode()) == b'{"model": "glm"}'


def test_renews_a_login_that_is_not_accepted(world):
    world.accepts.discard("real-1")
    assert ask(world)[0] == 200
    assert [sent["authorization"] for _, sent, _ in world.got] == ["Bearer real-1", "Bearer real-2"]


def test_a_login_that_stays_refused_is_tried_once_more_only(world):
    world.accepts.clear()
    assert ask(world)[0] == 401 and len(world.got) == 2


def test_stops_at_the_session_limit(world):
    assert [ask(world)[0] for _ in range(4)] == [200, 200, 200, 429]
    world.proxy.requests = 10
    assert ask(world, body={"model": "glm", "text": "x" * 1024 * 1024})[0] == 429


def test_without_a_login_it_says_so_and_goes_on(world):
    world.login.error = "sign in to Vibe"
    assert ask(world)[0] == 502 and not world.got
    world.login.error = None
    assert ask(world)[0] == 200


def test_keeps_secrets_out_of_the_log_and_the_folders(world):
    ask(world, body={"model": "glm", "text": "private words"})
    ask(world, path="/v1/users/me")
    connect(world, "example.com:443")
    log = "\n".join(world.said)
    assert "/v1/users/me" in log and "example.com" in log
    assert not any(secret in log for secret in ("real-1", "dummy", "private words"))
    assert sorted(p.name for p in world.shared.iterdir()) == ["ca.pem", "proxy.sock"]
    assert not list(world.private.iterdir()) and b"PRIVATE" not in (world.shared / "ca.pem").read_bytes()


def test_the_authority_is_good_for_the_model_host_only(world):
    raw, _ = connect(world)
    context = ssl.create_default_context(cafile=str(world.shared / "ca.pem"))
    with pytest.raises(ssl.SSLCertVerificationError):
        context.wrap_socket(raw, server_hostname="github.com")


def test_connections_that_trickle_do_not_keep_others_out(world, monkeypatch):
    monkeypatch.setattr("code_review.model_proxy.ASKING_TIMEOUT", 0.3)
    stop, held = threading.Event(), []

    def trickle():
        raw = socket.socket(socket.AF_UNIX)
        raw.connect(str(world.shared / "proxy.sock"))
        held.append(raw)
        while not stop.wait(0.05):
            try:
                raw.sendall(b"C")
            except OSError:
                return

    threads = [threading.Thread(target=trickle, daemon=True) for _ in range(AT_ONCE)]
    for thread in threads:
        thread.start()
    while len(held) < AT_ONCE:
        time.sleep(0.01)
    assert ask(world)[0] == 200
    stop.set()


def test_a_slow_answer_is_not_cut_off(world, monkeypatch):
    monkeypatch.setattr("code_review.model_proxy.ASKING_TIMEOUT", 0.2)
    world.gate.clear()
    answer = ask(world, stream=True)
    time.sleep(0.4)
    world.gate.set()
    assert answer.read() == b"data: one\n\ndata: two\n\n"


def test_no_control_characters_go_to_the_host(world):
    raw, _ = connect(world)
    context = ssl.create_default_context(cafile=str(world.shared / "ca.pem"))
    with context.wrap_socket(raw, server_hostname=HOST) as inner:
        head = f"POST {PATH} HTTP/1.1\r\nUser-Agent: a\r b\r\nContent-Length: 15\r\n\r\n"
        inner.sendall(head.encode() + b'{"model":"glm"}')
        assert inner.recv(100).startswith(b"HTTP/1.1 403") and not world.got


def test_a_session_past_its_limit_costs_no_parsing(world, monkeypatch):
    world.proxy.requests = 1
    assert ask(world, body=b"[" * 100_000)[0] == 403  # nested too deep to read, and counted
    monkeypatch.setattr("code_review.model_proxy.json.loads", lambda _: pytest.fail("parsed"))
    assert ask(world)[0] == 429
