import asyncio
import signal
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from code_review.__main__ import deliver, work
from code_review.outbox import Outbox
from code_review.store import Store

PROGRAM = """
import asyncio, sys
from starlette.applications import Starlette
from code_review.__main__ import Server, run

async def job():
    while not all(s.started for s in servers):
        await asyncio.sleep(0.01)
    print("up", flush=True)
    if sys.argv[1] == "fails":
        raise ValueError("broken")
    await asyncio.sleep(60)

servers = [Server(Starlette(), int(sys.argv[2])), Server(Starlette(), int(sys.argv[3]), lifespan="off")]
asyncio.run(run(servers, [job()]))
"""


def start(how):
    with socket.socket() as a, socket.socket() as b:
        a.bind(("127.0.0.1", 0))
        b.bind(("127.0.0.1", 0))
        ports = [str(s.getsockname()[1]) for s in (a, b)]
    pipes = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
    return subprocess.Popen([sys.executable, "-c", PROGRAM, how, *ports], **pipes)


@pytest.mark.parametrize("name", [signal.SIGTERM, signal.SIGINT])
def test_stops_cleanly_on_a_signal(name):
    program = start("works")
    assert program.stdout.readline() == "up\n"
    program.send_signal(name)
    _, errors = program.communicate(timeout=10)
    assert (program.returncode, errors) == (0, "")


def test_a_broken_part_ends_the_service():
    program = start("fails")
    _, errors = program.communicate(timeout=10)
    assert program.returncode == 1 and "ValueError: broken" in errors


def test_messages_go_out_while_a_pass_is_still_busy(tmp_path):
    outbox, sent, busy, over = Outbox(Store(str(tmp_path / "t.db"))), [], threading.Event(), threading.Event()

    def tick():
        outbox.add("a", "check", {})
        outbox.add("b", "relay", {})  # Relay is away
        busy.set()
        over.wait(10)

    async def check(key, payload, maybe):
        sent.append((key, busy.is_set() and not over.is_set()))
        return "1"

    async def main():
        service = SimpleNamespace(tick=tick, reviewers=SimpleNamespace(stop_idle=lambda: None))
        jobs = [
            asyncio.create_task(work(service, SimpleNamespace(started=True), 60)),
            asyncio.create_task(
                deliver(outbox, {"check": check, "relay": check}, SimpleNamespace(connected=False))
            ),
        ]
        try:
            async with asyncio.timeout(8):
                while not sent:
                    await asyncio.sleep(0.05)
        finally:
            over.set()
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)

    asyncio.run(main())
    assert sent == [("a", True)]
