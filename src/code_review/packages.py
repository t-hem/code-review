"""Installs what a project's tests need, before its reviewer starts in a sandbox without a network.

Installing runs code from the pull request (build scripts, install scripts), so this has a sandbox of its own: it can
write only the review's folder, has no login or key in it, and reaches only the sites packages come from.

    install(desk, "uv sync --locked", tools)      # runs in desk/code
"""

import contextlib
import os
import pathlib
import select
import socket
import subprocess
import sys
import tempfile
import threading
from typing import Self

SITES = {
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "github.com",
    "codeload.github.com",
}
PORT = 3128  # inside, where nothing else listens
LIMIT = 300  # seconds
QUIET = 60
AT_ONCE = 64
ETC = (
    "alternatives",
    "ld.so.cache",
    "ld.so.conf",
    "ld.so.conf.d",
    "nsswitch.conf",
    "ssl/certs",
    "ssl/openssl.cnf",
)


class Failed(Exception):
    """The packages could not be installed. Says why, in the installer's own last words."""


def install(desk: pathlib.Path, command: str, tools: list[str], limit: float = LIMIT) -> None:
    with tempfile.TemporaryDirectory(prefix="code-review-") as made:
        run = pathlib.Path(made)
        (run / "hosts").write_text("127.0.0.1 localhost\n")
        with Door(run / "out.sock"), tempfile.TemporaryFile() as said:
            try:
                code = subprocess.run(
                    sandbox(desk, command, tools, run),
                    env=environment(desk, tools) | {k: os.environ[k] for k in BUS if k in os.environ},
                    stdin=subprocess.DEVNULL,
                    stdout=said,
                    stderr=said,
                    timeout=limit,
                    check=False,
                ).returncode
            except subprocess.TimeoutExpired:
                code = f"stopped after {limit:g} seconds"
            if code:
                said.seek(max(0, said.seek(0, os.SEEK_END) - 3000))
                words = said.read().decode(errors="replace").strip()
                raise Failed(f"{command} failed ({code}):\n{words}")


BUS = (
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
)  # for systemd-run, and taken out again before the sandbox


def environment(desk: pathlib.Path, tools: list[str]) -> dict[str, str]:
    proxy = f"http://127.0.0.1:{PORT}"
    places = [str(p / "bin") if (p / "bin").is_dir() else str(p.parent) for p in map(pathlib.Path, tools)]
    return {
        "HOME": str(pathlib.Path.home()),
        "PATH": ":".join([*places, "/usr/bin"]),
        "LANG": "C.UTF-8",
        **{name: proxy for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")},
        **{name: "127.0.0.1,localhost" for name in ("NO_PROXY", "no_proxy")},
        # In the review's own folder, so that one pull request can't leave anything for another.
        "UV_CACHE_DIR": str(desk / "cache" / "uv"),
        "npm_config_cache": str(desk / "cache" / "npm"),
        "UV_PYTHON_DOWNLOADS": "never",
        "npm_config_update_notifier": "false",
        # There is no SSH key in here, and public repositories don't need one.
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "url.https://github.com/.insteadOf",
        "GIT_CONFIG_VALUE_0": "ssh://git@github.com/",
        "GIT_CONFIG_KEY_1": "url.https://github.com/.insteadOf",
        "GIT_CONFIG_VALUE_1": "git@github.com:",
        "GIT_TERMINAL_PROMPT": "0",
    }


def sandbox(desk: pathlib.Path, command: str, tools: list[str], run: pathlib.Path) -> list[str]:
    here = str(pathlib.Path(__file__).resolve())
    etc = [arg for name in ETC for arg in ("--ro-bind-try", f"/etc/{name}", f"/etc/{name}")]
    return [
        *("systemd-run", "--user", "--scope", "--quiet", "--collect"),
        *("-p", "MemoryMax=6G", "-p", "MemorySwapMax=0", "-p", "TasksMax=2048"),
        # A fifth of the usual share when the CPU is full. nice wouldn't do: it can stop counting between services.
        *("-p", "CPUWeight=20"),
        *(
            "/usr/bin/bwrap",
            "--unshare-all",
            "--unshare-user",
            "--disable-userns",
            "--die-with-parent",
            "--new-session",
        ),
        *(arg for name in BUS for arg in ("--unsetenv", name)),
        *("--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin"),
        *("--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64"),
        *("--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(pathlib.Path.home())),
        *etc,
        *(arg for tool in tools for arg in ("--ro-bind", tool, tool)),
        *("--ro-bind", here, "/run/inside.py", "--ro-bind", str(run), "/run/door"),
        *("--ro-bind", str(run / "hosts"), "/etc/hosts"),
        *("--bind", str(desk), str(desk), "--chdir", str(desk / "code"), "--"),
        *("/usr/bin/python3", "-I", "/run/inside.py", "/run/door/out.sock", command),
    ]


class Door:
    """The only way out of the sandbox: a proxy on a socket file that connects to the package sites and nowhere else."""

    def __init__(self, path: pathlib.Path, connect=socket.create_connection):
        self.path, self.connect = path, connect
        self.places = threading.Semaphore(AT_ONCE)

    def __enter__(self) -> Self:
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(self.path))
        self.listener.listen(AT_ONCE)
        threading.Thread(target=serve, args=(self.listener, self._one), daemon=True).start()
        return self

    def __exit__(self, *_) -> None:
        with contextlib.suppress(OSError):
            self.listener.shutdown(socket.SHUT_RDWR)
        self.listener.close()

    def _one(self, client: socket.socket) -> None:
        with self.places:
            client.settimeout(QUIET)
            head = b""
            while not head.endswith(
                b"\r\n\r\n"
            ):  # one byte at a time, since what follows belongs to the site
                piece = client.recv(1)
                if not piece or len(head) > 8192:
                    return
                head += piece
            method, _, rest = head.split(b"\r\n")[0].decode("ascii", "replace").partition(" ")
            site, _, port = rest.partition(" ")[0].rpartition(":")
            if method != "CONNECT" or site not in SITES or port != "443":
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            with self.connect((site, 443), timeout=20) as out:
                client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                join(client, out)


def serve(listener: socket.socket, handle) -> None:
    def one(client: socket.socket) -> None:
        with contextlib.suppress(OSError), client:
            handle(client)

    while True:
        try:
            client, _ = listener.accept()
        except OSError:
            return
        threading.Thread(target=one, args=(client,), daemon=True).start()


def join(a: socket.socket, b: socket.socket) -> None:
    """Pass on what either side sends, until both are done or nothing has moved for a while."""
    other = {a: b, b: a}
    reading = [a, b]
    while reading:
        ready = select.select(reading, [], [], QUIET)[0]
        if not ready:
            return
        for side in ready:
            if data := side.recv(65536):
                other[side].sendall(data)
            else:
                reading.remove(side)
                other[side].shutdown(socket.SHUT_WR)


def inside(door: str, command: str) -> int:
    """In the sandbox: a local port that leads to the door, and then the command."""
    listener = socket.create_server(("127.0.0.1", PORT))

    def through(client: socket.socket) -> None:
        with socket.socket(socket.AF_UNIX) as out:
            out.connect(door)
            join(client, out)

    threading.Thread(target=serve, args=(listener, through), daemon=True).start()
    return subprocess.run(["/bin/sh", "-c", command], check=False).returncode


if __name__ == "__main__":
    sys.exit(inside(*sys.argv[1:]))
