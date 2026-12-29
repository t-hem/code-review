"""Messages that must go out once, retried on their own and apart from any review."""

import json
import time
from collections.abc import Awaitable, Callable

from .store import Store

SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox(
  key TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'waiting',
  attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0, ref TEXT, error TEXT);
"""


class NotSent(Exception):
    """The message certainly didn't go out, so sending it again is safe."""


# Gets the key, the payload and whether an earlier attempt may have arrived. In that case it has to look first.
Handler = Callable[[str, dict, bool], Awaitable[str]]


class Outbox:
    def __init__(self, store: Store):
        self.store = store
        self.db.executescript(SCHEMA)

    @property
    def db(self):
        return self.store.db

    def add(self, key: str, kind: str, payload: dict) -> None:
        """Queue a message. The same key again changes nothing."""
        self.db.execute(
            "INSERT OR IGNORE INTO outbox(key,kind,payload) VALUES(?,?,?)", (key, kind, json.dumps(payload))
        )

    async def flush(self, handlers: dict[str, Handler], now: float | None = None) -> None:
        now = time.time() if now is None else now
        rows = self.db.execute(
            "SELECT * FROM outbox WHERE state<>'sent' AND due<=? ORDER BY rowid", (now,)
        ).fetchall()
        for row in rows:
            if row["kind"] not in handlers:
                continue
            maybe = row["state"] == "sending"  # we stopped, or got no answer, in the middle of an attempt
            attempts = row["attempts"] + 1
            self.db.execute(
                "UPDATE outbox SET state='sending',attempts=? WHERE key=?", (attempts, row["key"])
            )
            try:
                ref = await handlers[row["kind"]](row["key"], json.loads(row["payload"]), maybe)
            except Exception as error:  # noqa: BLE001 - one bad message must not hold up the others
                state = "waiting" if isinstance(error, NotSent) and not maybe else "sending"
                due = now + min(900, 5 * 2 ** min(attempts, 10))
                self.db.execute(
                    "UPDATE outbox SET state=?,due=?,error=? WHERE key=?",
                    (state, due, f"{type(error).__name__}: {error}"[:500], row["key"]),
                )
            else:
                self.db.execute(
                    "UPDATE outbox SET state='sent',ref=?,error=NULL WHERE key=?", (ref, row["key"])
                )
