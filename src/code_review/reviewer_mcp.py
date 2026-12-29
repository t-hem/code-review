"""The MCP tools a reviewer gets. Its bearer token decides which review it may touch."""

from typing import Literal

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route

from .store import Refused, Store


class Finding(BaseModel):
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


def build(store: Store, port: int) -> FastMCP:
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
        """The commit to review now, and the earlier findings that are still open."""
        review = review_of(ctx)
        current = store.current_round(review)
        if current is None:
            raise ToolError("No commit is waiting for review")
        return {
            "round": current["number"],
            "sha": current["sha"],
            "state": current["state"],
            "open_findings": store.open_findings(review),
        }

    @server.tool()
    def submit_review(
        ctx: Context, sha: str, summary: str, findings: list[Finding], prior: list[Prior]
    ) -> dict:
        """Report the result for one commit. Call it once per round.

        `findings` holds new findings only; the service numbers them. `prior` gives every earlier open finding, by
        its ID, a disposition and a note saying what you checked. Repeating the same call is safe.
        """
        try:
            return store.submit(
                review_of(ctx),
                sha,
                summary,
                [f.model_dump() for f in findings],
                [p.model_dump() for p in prior],
            )
        except Refused as error:
            raise ToolError(str(error)) from None

    return server


def build_app(store: Store, port: int) -> Starlette:
    app = build(store, port).streamable_http_app()

    async def refuse(request) -> Response:
        """A client may listen for messages from the server, and MCP lets a server without any refuse. We send none,
        and an open stream would keep the service from stopping."""
        return Response(status_code=405, headers={"Allow": "POST"})

    app.router.routes.insert(0, Route("/mcp", refuse, methods=["GET"]))
    return app
