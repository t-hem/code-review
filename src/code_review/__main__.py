"""Run the service: uv run python -m code_review"""

import asyncio
import contextlib
import logging
import os

import httpx
import uvicorn
from relay_client import RelayClient

from .checkouts import Checkouts
from .config import HOME, load
from .github import GitHub
from .relay import Poster, answer
from .reviewer_mcp import build
from .service import Service
from .store import Store
from .switchboard import Switchboard
from .web import build as build_web

log = logging.getLogger("code_review")


def secret(name: str) -> str:
    path = HOME / name
    if path.stat().st_mode & 0o077:
        raise SystemExit(f"{path} must be readable by its owner only")
    return path.read_text().strip()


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
    service = Service(config, store, github, board, Checkouts(config.data, github.token))
    app = build(store, config.port).streamable_http_app()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=config.port, log_level="warning"))
    web = uvicorn.Server(
        uvicorn.Config(build_web(service), host="127.0.0.1", port=config.web_port, log_level="warning")
    )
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
            return await asyncio.to_thread(service.command, agent, name, repo, rest)
        except httpx.HTTPError as error:
            log.warning("a command failed: %s", error)
            return "GitHub didn't accept that or didn't answer. Check the repository and try again."

    async def listen() -> None:
        async for wake in relay.wakes():
            for message in wake.messages:
                await answer(relay, store, message, command)

    async def work() -> None:
        while not server.started:
            await asyncio.sleep(0.1)
        handlers = {"relay": Poster(relay, config.channel).send, "comment": comment, "check": check}
        while True:
            await asyncio.to_thread(service.tick)
            await asyncio.to_thread(service.stop_idle)
            await service.outbox.flush(
                handlers if relay.connected else {k: v for k, v in handlers.items() if k != "relay"}
            )
            await asyncio.sleep(config.poll)

    connecting = asyncio.create_task(relay.connect(wait=True))
    listening = asyncio.create_task(listen())
    tasks = [
        asyncio.create_task(work()),
        asyncio.create_task(server.serve()),
        asyncio.create_task(web.serve()),
        listening,
    ]
    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in [*tasks, connecting]:
        task.cancel()
    await asyncio.gather(*tasks, connecting, return_exceptions=True)
    with contextlib.suppress(Exception):
        await relay.close()
    for task in done:
        task.result()


if __name__ == "__main__":
    asyncio.run(main())
