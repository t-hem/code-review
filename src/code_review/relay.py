"""Relay: posting once, also when an answer got lost, and the commands agents send."""

import logging
import re

from relay_client import RelayClient, RelayError, RelayUnavailable, ToolResult

from .outbox import NotSent
from .store import Store

log = logging.getLogger("code_review")

COMMAND = re.compile(
    r"(open)\s+([\w./-]+)\s+([\w./-]+(?:\s+.+)?)|(register)\s+([\w./-]+?)\s*#(\d+)|(accept)\s+incident()\s+(\d+)"
    r"|(explain|later)\s+([\w./-]+?)\s*#(\d+\s+CR-\d+\s+.+)"
    r"|(accept\s+risk)\s+([\w./-]+)\s+(CR-\d+\s+.+)"
    r"|(retain)\s+(codespace)\s+([\w.-]+\s+\d+)"
    r"|(continue)\s+([\w./-]+?)\s*#(\d+)|(retain)\s+([\w./-]+)\s+([\w./-]+)",
    re.IGNORECASE,
)
HELP = (
    "Send one of these as a direct message:\n"
    "open <repo> <branch> <title>   opens a PR for a branch you pushed\n"
    "register <repo>#<number>   tells me a PR is yours\n"
    "explain <repo>#<number> <finding> <why the code is right>   lets the reviewer judge your answer\n"
    "later <repo>#<number> <finding> <reason>   leaves a medium finding for a later PR\n"
    "accept risk <repo> <finding> <reason>   leaves a finding of a full review alone on purpose\n"
    "retain <repo> <branch>   keeps an old branch out of the weekly check\n"
    "retain codespace <name> <days>   stops the warnings about a codespace for that long"
)


def parse(line: str) -> tuple[str, str, str] | None:
    match = COMMAND.fullmatch(line.strip().strip("`"))
    if not match:
        return None
    name, repo, rest = [g for g in match.groups() if g is not None]
    return " ".join(name.lower().split()), repo, rest


class Poster:
    def __init__(self, relay: RelayClient, channel: str = "#general"):
        self.relay, self.channel = relay, channel

    async def send(self, key: str, payload: dict, maybe_sent: bool) -> str:
        """An outbox handler. Mentions `agent`, or the contact of `application` if there is no agent. The IDs in
        `people` are shown as names, without telling them."""
        channel = payload.get("channel") or self.channel
        marker = f"[{key}]"
        if maybe_sent and (found := await self._find(channel, marker)):
            return found
        agent = payload.get("agent")
        mention = f"@{await self._name(agent)}" if agent else await self._contact(payload)
        said = payload["text"]
        if names := {person: await self._name(person) for person in payload.get("people", [])}:
            # One ID may begin another, so the longest is tried first and nothing is replaced twice.
            ids = "|".join(re.escape(person) for person in sorted(names, key=len, reverse=True))
            said = re.sub(ids, lambda found: names[found[0]], said)
        text = " ".join(part for part in (mention, said) if part)
        arguments = {"channel": channel, "message": f"{text}\n{marker}"}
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
        posted = result.data["message_id"]
        if payload.get("agent") in unreached(result) and (contact := await self._contact(payload)):
            # Best effort: the author still finds the post when their session is back.
            note = f"{contact} The author can't be woken right now. Can you see to this?\n{marker}"
            await self.relay.call_tool(
                "post_to_channel", {"channel": channel, "message": note, "reply_to": posted}
            )
        return str(posted)

    async def _name(self, agent: str) -> str:
        """The agent's name now, since names can change. The ID wakes them too, so it does if there is no answer."""
        found = await self.relay.call_tool("get_agent_description", {"agent_id": agent})
        name = re.search(rf"^ID: {re.escape(agent)}\nUsername: @([\w.-]+)$", found, re.MULTILINE)
        return name[1] if name and not found.is_error else agent

    async def _contact(self, payload: dict) -> str | None:
        if not payload.get("application"):
            return None
        found = await self.relay.call_tool("get_application_contact", {"application": payload["application"]})
        return found.data.get("mention") if not found.is_error else None

    async def _find(self, channel: str, marker: str) -> str | None:
        """Whether an earlier attempt arrived. Raises if Relay can't say, so that nothing is sent twice."""
        arguments = {"recipient_or_channel": channel, "limit": 200}
        history = await self.relay.call_tool("get_conversation_history", arguments)
        if history.is_error:
            raise RelayUnavailable(str(history))
        return "found in history" if marker in history else None


def unreached(result: ToolResult) -> list[str]:
    """Who a message didn't wake and won't, so that the project's contact can be told instead."""
    return [
        w["recipient_id"] for w in result.data.get("wakes", []) if w["status"] in ("not_requested", "failed")
    ]


async def answer(relay: RelayClient, store: Store, message: dict, command) -> None:
    """Carry out what a direct message asks. The sender is who Relay recorded, never what the text claims.

    After a restart Relay sends every unread message again, so the ones already answered are remembered."""
    number, sender = message["message_id"], message["sender_id"]
    if message["channel"] is not None or sender == relay.identity["id"]:
        return
    if store.db.execute("SELECT 1 FROM answered WHERE message=?", (number,)).fetchone():
        return
    read = await relay.call_tool("get_message", {"message_id": number})
    if read.is_error or read.data.get("sender_id") != sender:
        return
    lines = [line[2:] for line in read.splitlines() if line.startswith("> ")]
    asked = next((found for line in lines if (found := parse(line))), None)
    try:
        said = await command(sender, *asked) if asked else HELP
    except (
        Exception
    ):  # Relay would send the same message again after a restart, so it must not end the service
        log.exception("message %s could not be carried out", number)
        said = "That went wrong on my side. It's in my log."
    sent = await relay.call_tool("send_dm", {"recipient_id": sender, "message": said, "reply_to": number})
    if sent.failure not in ("refused", "unreachable"):
        store.db.execute("INSERT OR IGNORE INTO answered VALUES(?)", (number,))
