"""Posting to Relay, once, also when an answer got lost."""

from relay_client import RelayClient, RelayError, RelayUnavailable, ToolResult

from .outbox import NotSent


class Poster:
    def __init__(self, relay: RelayClient, channel: str = "#general"):
        self.relay, self.channel = relay, channel

    async def send(self, key: str, payload: dict, maybe_sent: bool) -> str:
        """An outbox handler. `payload` has `text` and, for a report, `file` and `name`."""
        marker = f"[{key}]"
        if maybe_sent and (found := await self._find(marker)):
            return found
        arguments = {"channel": self.channel, "message": f"{payload['text']}\n{marker}"}
        if payload.get("file"):
            try:
                upload = await self.relay.upload(payload["file"].encode(), payload["name"])
            except RelayError as error:
                raise NotSent(str(error)) from error
            arguments["files"] = [upload["file_id"]]
        result = await self.relay.call_tool("post_to_channel", arguments)
        if result.failure in ("refused", "unreachable"):
            raise NotSent(str(result))
        if result.failure:
            raise RelayUnavailable(str(result))
        return str(result.data["message_id"])

    async def _find(self, marker: str) -> str | None:
        """Whether an earlier attempt arrived. Raises if Relay can't say, so that nothing is sent twice."""
        arguments = {"recipient_or_channel": self.channel, "limit": 200}
        history = await self.relay.call_tool("get_conversation_history", arguments)
        if history.is_error:
            raise RelayUnavailable(str(history))
        return "found in history" if marker in history else None


def unreached(result: ToolResult) -> list[str]:
    """Who a message didn't wake and won't, so that the project's owner can be told instead."""
    return [w["recipient_id"] for w in result.data.get("wakes", []) if w["status"] in ("not_requested", "failed")]
