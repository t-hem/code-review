"""The MCP tools a reviewer gets. Its bearer token decides which review it may touch.

A reviewer of someone else's code has no other tools, so what it can do and read is exactly what is here."""

import asyncio
import subprocess
from typing import Literal

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route

from .checkouts import Checkouts
from .origin import OURS
from .store import Refused, Store

REPORT = ["get_review_context", "submit_review"]
READ = ["list_files", "read_file", "read_diff", "search_code"]
PAGE = 60_000  # characters


class Finding(BaseModel):
    kind: Literal["defect", "quality"] = "defect"
    severity: Literal["critical", "high", "medium", "low"]
    title: str
    location: str
    evidence: str
    impact: str
    fix: str


class Prior(BaseModel):
    id: str
    disposition: Literal["resolved", "still_open", "withdrawn"]
    note: str


def page(text: str, start: int) -> str:
    """Lines from `start`, as many as fit, and where to go on."""
    lines, out, size = text.splitlines(), [], 0
    for number, line in enumerate(lines[max(start, 1) - 1 :], max(start, 1)):
        line = line if len(line) <= 2000 else line[:2000] + " [line cut]"
        size += len(line) + 1
        if size > PAGE:
            return "\n".join([*out, f"[more: call again with start={number}]"])
        out.append(line)
    return "\n".join(out) or "[nothing]"


def build(store: Store, port: int, trees: Checkouts | None = None) -> FastMCP:
    server = FastMCP("code-review", host="127.0.0.1", port=port, stateless_http=True, json_response=True)

    def review_of(ctx: Context) -> int:
        header = ctx.request_context.request.headers.get("authorization", "")
        row = store.db.execute(
            "SELECT review FROM sessions WHERE token=? AND state<>'ended'", (header.removeprefix("Bearer "),)
        ).fetchone()
        if row is None:
            raise ToolError("Unknown reviewer token")
        return row["review"]

    @server.tool()
    def get_review_context(ctx: Context) -> dict:
        """The commit to review now, the earlier findings that are still open with their author's answers, and problems left
        alone on purpose."""
        review = review_of(ctx)
        current = store.current_round(review)
        if current is None:
            raise ToolError("No commit is waiting for review")
        about = store.db.execute("SELECT * FROM reviews WHERE id=?", (review,)).fetchone()
        # A stranger's reviewer writes in public, so it doesn't hear of them. Only a full review can answer their IDs.
        known = store.accepted(about["repo"]) if about["origin"] == OURS else []
        told = ("severity", "title", "location", "reason") + (() if about["pr"] else ("id",))
        return {
            "round": current["number"],
            "sha": current["sha"],
            "state": current["state"],
            "open_findings": store.open_findings(review),
            "accepted_risks": [{k: risk[k] for k in told} for risk in known],
            "left_for_later": [
                {k: f[k] for k in ("severity", "title", "location", "reason")}
                for f in store.left_for_later(review)
            ],
        }

    @server.tool()
    def submit_review(
        ctx: Context, round: int, sha: str, summary: str, findings: list[Finding], prior: list[Prior]
    ) -> dict:
        """Report the result of one round. Call it once per round, with the round and sha from get_review_context.

        `findings` holds new findings only; the service numbers them. `prior` gives every earlier open finding, by
        its ID, a disposition and a note saying what you checked. An accepted risk needs none, but can be resolved. Repeating the same call is safe.
        """
        try:
            return store.submit(
                review_of(ctx),
                round,
                sha,
                summary,
                [f.model_dump() for f in findings],
                [p.model_dump() for p in prior],
            )
        except Refused as error:
            raise ToolError(str(error)) from None

    async def read(ctx: Context, start: int, get) -> str:
        """`get` receives the repository, the commit under review and the commit it is compared with."""
        review = review_of(ctx)
        current = store.current_round(review)
        if current is None or trees is None:
            raise ToolError("No commit is waiting for review")
        repo = store.db.execute("SELECT repo FROM reviews WHERE id=?", (review,)).fetchone()["repo"]
        try:
            return page(await asyncio.to_thread(get, repo, current["sha"], current["base"]), start)
        except (RuntimeError, ValueError, subprocess.TimeoutExpired):
            raise ToolError("Not found at this commit") from None

    @server.tool()
    async def list_files(ctx: Context, folder: str = "", start: int = 1) -> str:
        """The files at the commit under review, in one folder or all of them."""
        return await read(ctx, start, lambda repo, sha, base: trees.files(repo, sha, folder))

    @server.tool()
    async def read_file(ctx: Context, path: str, start: int = 1) -> str:
        """A file at the commit under review, from line `start`."""
        return await read(ctx, start, lambda repo, sha, base: trees.text(repo, sha, path))

    @server.tool()
    async def read_diff(ctx: Context, path: str = "", start: int = 1) -> str:
        """What the pull request changes, in one file or folder or all of it. `start` is a line of the diff."""
        return await read(ctx, start, lambda repo, sha, base: trees.diff(repo, base, sha, path))

    @server.tool()
    async def search_code(ctx: Context, words: str, folder: str = "", start: int = 1) -> str:
        """Lines containing exactly these words at the commit under review."""
        return await read(ctx, start, lambda repo, sha, base: trees.search(repo, sha, words, folder))

    return server


def build_app(store: Store, port: int, trees: Checkouts | None = None) -> Starlette:
    app = build(store, port, trees).streamable_http_app()

    async def refuse(request) -> Response:
        """A client may listen for messages from the server, and MCP lets a server without any refuse. We send none,
        and an open stream would keep the service from stopping."""
        return Response(status_code=405, headers={"Allow": "POST"})

    app.router.routes.insert(0, Route("/mcp", refuse, methods=["GET"]))
    return app
