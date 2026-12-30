import shutil
import socket
import subprocess
import threading

import pytest

from code_review.packages import Door, Failed, environment, install


def ask(path, line, after=b""):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(str(path))
        client.sendall(line.encode() + b"\r\nHost: x\r\n\r\n" + after)
        client.shutdown(socket.SHUT_WR)
        got = b""
        while piece := client.recv(1000):
            got += piece
        return got


def test_the_door_leads_only_to_package_sites(tmp_path):
    asked = []

    def connect(address, timeout):
        asked.append(address)
        ours, site = socket.socketpair()

        def answer():
            with site:
                site.sendall(site.recv(100).upper())

        threading.Thread(target=answer, daemon=True).start()
        return ours

    with Door(tmp_path / "s", connect):
        assert (
            ask(tmp_path / "s", "CONNECT pypi.org:443 HTTP/1.1", b"hello") == b"HTTP/1.1 200 OK\r\n\r\nHELLO"
        )
        for line in (
            "CONNECT example.com:443 HTTP/1.1",
            "CONNECT pypi.org:22 HTTP/1.1",
            "CONNECT pypi.org.evil.net:443 HTTP/1.1",
            "CONNECT 127.0.0.1:7788 HTTP/1.1",
            "GET http://pypi.org/ HTTP/1.1",
        ):
            assert ask(tmp_path / "s", line).startswith(b"HTTP/1.1 403")
    assert asked == [("pypi.org", 443)]


def test_nothing_secret_goes_in(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_TOKEN", "hunter2")
    assert "hunter2" not in str(environment(tmp_path, []))


def able() -> bool:
    if not (shutil.which("bwrap") and shutil.which("systemd-run")):
        return False
    try:
        with_it = [
            "systemd-run",
            "--user",
            "--scope",
            "-q",
            "bwrap",
            "--unshare-all",
            "--ro-bind",
            "/",
            "/",
            "true",
        ]
        return subprocess.run(with_it, capture_output=True, timeout=10, check=False).returncode == 0
    except subprocess.TimeoutExpired:
        return False


@pytest.mark.skipif(not able(), reason="needs bubblewrap and a systemd user session")
def test_the_sandbox(tmp_path, monkeypatch):
    desk = tmp_path / "desk"
    (desk / "code").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.write_text("private")
    install(desk, f"echo done > made; test ! -e {outside}; ls -A ~ > home; env > env", [])
    assert (desk / "code" / "made").read_text() == "done\n" and not (desk / "code" / "home").read_text()
    assert "DBUS" not in (desk / "code" / "env").read_text()
    with pytest.raises(Failed, match="(?s)failed.*oh no"):
        install(desk, f"test -e {outside} || echo oh no; exit 3", [])
    with pytest.raises(Failed, match="stopped after"):
        install(desk, "sleep 20", [], limit=1)
