"""Run the service: uv run python -m code_review"""

import asyncio
import contextlib
import logging
import os
import signal

import httpx
import uvicorn
from relay_client import RelayClient

from .account import Account
from .checkouts import Checkouts
from .commands import Commands
from .config import HOME, load
from .github import GitHub
from .outbox import Handler, Outbox
from .relay import Poster, answer
from .reviewer_mcp import build_app
from .service import Service
from .store import Store
from .switchboard import Switchboard
from .web import build as build_web

log = logging.getLogger("code_review")

DELIVER_EVERY = 2  # seconds


def secret(name: str) -> str:
    path = HOME / name
    if path.stat().st_mode & 0o077:
        raise SystemExit(f"{path} must be readable by its owner only")
    return path.read_text().strip()


class Server(uvicorn.Server):
    def __init__(self, app, port: int, **options):
        super().__init__(
            uvicorn.Config(
                app, host="127.0.0.1", port=port, log_level="warning", timeout_graceful_shutdown=5, **options
            )
        )

    @contextlib.contextmanager
    def capture_signals(self):
        yield  # there are two servers in this process, so `run` handles the signals


async def run(servers: list[Server], jobs: list) -> None:
    """Run everything until a signal to stop, or until one of them ends, which is a fault."""
    stop = asyncio.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(name, stop.set)
    serving = [asyncio.create_task(server.serve()) for server in servers]
    working = [asyncio.create_task(job) for job in jobs]
    stopping = asyncio.create_task(stop.wait())
    done, _ = await asyncio.wait([*serving, *working, stopping], return_when=asyncio.FIRST_COMPLETED)
    for server in servers:
        server.should_exit = True
    for task in [*working, stopping]:
        task.cancel()
    await asyncio.gather(*serving, *working, stopping, return_exceptions=True)
    if stopping not in done:
        for task in done:
            task.result()
        raise RuntimeError("a part of the service ended by itself")


async def work(service: Service, server: Server, poll: float) -> None:
    while not server.started:  # the reviewers need it
        await asyncio.sleep(0.1)
    while True:
        await asyncio.to_thread(service.tick)
        await asyncio.to_thread(service.reviewers.stop_idle)
        await asyncio.sleep(poll)


async def deliver(outbox: Outbox, handlers: dict[str, Handler], relay: RelayClient) -> None:
    """Beside `work`, so that a slow installation in one project doesn't hold up what is ready to be told."""
    while True:
        await outbox.flush({k: v for k, v in handlers.items() if k != "relay" or relay.connected})
        await asyncio.sleep(DELIVER_EVERY)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "mcp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    os.umask(0o077)
    config = load(HOME / "config.toml")
    config.data.mkdir(parents=True, exist_ok=True)
    store = Store(str(config.data / "reviews.db"))
    github = GitHub(config.app_id, secret("github-app.pem"))
    board = Switchboard(config.switchboard, secret("intake-key"))
    trees = Checkouts(config.data, github.token)
    # A token that can only read the account. Without one, its codespaces and billing aren't checked.
    person = Account(secret("account-token")) if (HOME / "account-token").exists() else None
    service = Service(config, store, github, board, trees, person)
    commands = Commands(config, store, github, service.weekly, service.account_watch)
    server = Server(build_app(store, config.port, trees), config.port)
    web = Server(build_web(service), config.web_port, lifespan="off")
    relay = RelayClient(config.relay, secret("relay-token"))

    async def comment(key: str, payload: dict, maybe: bool) -> str:
        def send() -> int:
            found = (
                github.find_comment(payload["repo"], payload["pr"], f"<!-- {payload['key']} -->")
                if maybe
                else None
            )
            return found or github.comment(payload["repo"], payload["pr"], payload["body"])

        return str(await asyncio.to_thread(send))

    async def check(key: str, payload: dict, maybe: bool) -> str:
        await asyncio.to_thread(
            github.finish_check,
            payload["repo"],
            payload["check"],
            payload["passed"],
            payload["title"],
            payload["summary"],
        )
        return str(payload["check"])

    async def command(agent: str, name: str, repo: str, rest: str) -> str:
        try:
            return await asyncio.to_thread(commands.run, agent, name, repo, rest)
        except httpx.HTTPError as error:
            log.warning("a command failed: %s", error)
            return "GitHub didn't accept that or didn't answer. Check the repository and try again."

    async def listen() -> None:
        async for wake in relay.wakes():
            for message in wake.messages:
                await answer(relay, store, message, command)

    handlers = {"relay": Poster(relay, config.channel).send, "comment": comment, "check": check}

    async def weekly() -> None:
        """Beside `work`, since a host that doesn't answer must not hold up the reviews."""
        while True:
            await asyncio.sleep(5)
            try:
                await asyncio.to_thread(service.account_watch.look)
            except Exception:
                log.exception("the hourly check of the GitHub account failed")
            try:
                await asyncio.to_thread(service.weekly.run)
            except Exception:
                log.exception("the weekly run failed")

    connecting = asyncio.create_task(relay.connect(wait=True))
    try:
        await run(
            [server, web],
            [
                work(service, server, config.poll),
                deliver(service.outbox, handlers, relay),
                listen(),
                weekly(),
            ],
        )
    finally:
        connecting.cancel()
        await asyncio.gather(connecting, return_exceptions=True)
        with contextlib.suppress(Exception):
            await relay.close()


if __name__ == "__main__":
    asyncio.run(main())
