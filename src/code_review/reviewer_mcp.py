"""The MCP tools a reviewer gets. Its bearer token decides which review it may touch."""

import hashlib
import hmac
from typing import Literal

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel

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


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def build(store: Store, tokens: dict[str, int], port: int) -> FastMCP:
    """`tokens` maps the digest of a reviewer's token to its review."""
    server = FastMCP("code-review", host="127.0.0.1", port=port, stateless_http=True, json_response=True)

    def review_of(ctx: Context) -> int:
        header = ctx.request_context.request.headers.get("authorization", "")
        given = digest(header.removeprefix("Bearer "))
        for known, review in tokens.items():
            if hmac.compare_digest(known, given):
                return review
        raise ToolError("Unknown reviewer token")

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
    def submit_review(ctx: Context, sha: str, summary: str, findings: list[Finding], prior: list[Prior]) -> dict:
        """Report the result for one commit. Call it once per round.

        `findings` holds new findings only; the service numbers them. `prior` gives every earlier open finding, by
        its ID, a disposition and a note saying what you checked. Repeating the same call is safe.
        """
        try:
            return store.submit(
                review_of(ctx), sha, summary, [f.model_dump() for f in findings], [p.model_dump() for p in prior]
            )
        except Refused as error:
            raise ToolError(str(error)) from None

    return server
