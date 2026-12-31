import asyncio
import re

import pytest
from relay_client import ToolResult

from code_review.origin import EXTERNAL, OURS
from code_review.outbox import NotSent, Outbox
from code_review.relay import Poster, unreached
from code_review.report import comment, markdown, post
from code_review.store import Store


@pytest.fixture
def outbox(tmp_path):
    return Outbox(Store(str(tmp_path / "t.db")))


class FakeRelay:
    """`answers` says what each post does: arrive, get lost on the way back, or be refused."""

    def __init__(self, *answers, history=True):
        self.answers, self.history, self.posts, self.files = list(answers), history, [], []
        self.looked = []

    async def upload(self, data, name):
        self.files.append((name, data))
        return {"file_id": f"file_{len(self.files)}"}

    async def call_tool(self, name, arguments):
        if name == "get_conversation_history":
            self.looked.append(arguments["recipient_or_channel"])
            text = "\n".join(p["message"] for p in self.posts)
            return ToolResult(text, None if self.history else "no_answer")
        if name == "get_agent_description":
            if arguments["agent_id"] != "agt_1":
                return ToolResult("## Error from get_agent_description\n\nNo participant", "refused")
            return ToolResult(
                "| @Other (agt_1) |\n\n## Agent @Robin\n\nID: agt_1\nUsername: @Robin\nApplication: Relay"
            )
        answer = self.answers.pop(0)
        if answer != "refused":
            self.posts.append(arguments)
        if answer == "sent":
            return ToolResult("ok", None, {"message_id": 9})
        return ToolResult("failed", answer)


def flush(outbox, relay, times=1):
    async def run():
        for i in range(times):
            await outbox.flush({"relay": Poster(relay).send}, now=i * 10_000)

    asyncio.run(run())


def state(outbox):
    return outbox.db.execute("SELECT state FROM outbox").fetchone()[0]


def test_sent_once(outbox):
    relay = FakeRelay("sent")
    for _ in range(2):
        outbox.add("k", "relay", {"text": "hello", "file": "# r", "name": "r.md"})
    flush(outbox, relay, 3)
    assert len(relay.posts) == 1 and relay.posts[0]["files"] == ["file_1"] and state(outbox) == "sent"


def test_mentions_an_agent_by_name_or_else_by_id(outbox):
    relay = FakeRelay("sent", "sent")
    outbox.add("a", "relay", {"text": "hello", "agent": "agt_1"})
    outbox.add("b", "relay", {"text": "hello", "agent": "agt_2"})
    flush(outbox, relay)
    assert [p["message"] for p in relay.posts] == ["@Robin hello\n[a]", "@agt_2 hello\n[b]"]


def test_lost_answer_is_not_sent_twice(outbox):
    relay = FakeRelay("no_answer")
    outbox.add("k", "relay", {"text": "hello"})
    flush(outbox, relay, 2)
    assert len(relay.posts) == 1 and state(outbox) == "sent"


def test_waits_while_relay_cannot_say(outbox):
    relay = FakeRelay("no_answer", history=False)
    outbox.add("k", "relay", {"text": "hello"})
    flush(outbox, relay, 3)
    assert len(relay.posts) == 1 and state(outbox) == "sending"


def test_refused_is_tried_again(outbox):
    relay = FakeRelay("refused", "sent")
    outbox.add("k", "relay", {"text": "hello"})
    flush(outbox, relay, 2)
    assert len(relay.posts) == 1 and state(outbox) == "sent"


def test_stopped_in_the_middle_looks_first(outbox):
    outbox.add("k", "x", {})
    outbox.db.execute("UPDATE outbox SET state='sending'")
    asked = []

    async def handler(key, payload, maybe):
        asked.append(maybe)
        if len(asked) == 1:
            raise NotSent("down")  # says nothing about the attempt before the stop
        return "1"

    async def run():
        await outbox.flush({"x": handler}, now=0)
        await outbox.flush({"x": handler}, now=10_000)

    asyncio.run(run())
    assert asked == [True, True]


def test_unreached():
    wakes = [
        {"recipient_id": str(i), "status": s}
        for i, s in enumerate(["queued", "not_requested", "failed", "batched"])
    ]
    assert unreached(ToolResult("", None, {"wakes": wakes})) == ["1", "2"]


def test_only_the_author_is_mentioned():
    finding = {k: "@everyone" for k in ("id", "severity", "title", "location", "evidence", "impact", "fix")}
    finding |= {"id": "CR-001", "severity": "high"}
    text = post("@Ash", "o/r", 1, 2, "abcdef123", "clear", "@here look @Robin", OURS)
    assert re.findall(r"@\w+", text) == ["@Ash"] and "merged automatically once" in text
    report = markdown("o/r", 1, 2, "abc", "changes_requested", "@here", [finding])
    assert not re.findall(r"@\w+", comment(report, "k")) and "CR-001" in report
    other = post("", "o/r", 1, 1, "abcdef123", "clear", "fine", EXTERNAL)
    assert "won't be fixed or merged" in other


def test_another_channel_and_people_by_name_without_a_mention(outbox):
    relay = FakeRelay("no_answer")
    said = {"text": "kept by agt_1 and agt_12", "people": ["agt_1", "agt_12"], "channel": "#weekly"}
    outbox.add("k", "relay", said)
    flush(outbox, relay, 2)
    (sent,) = relay.posts
    assert sent["channel"] == "#weekly" and sent["message"] == "kept by Robin and agt_12\n[k]"
    assert relay.looked == ["#weekly"]
