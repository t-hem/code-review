"""Watches the GitHub account that `account` reads, and says in Relay what needs a look."""

import logging
import time

import httpx

from . import account
from .config import Config
from .outbox import Outbox
from .report import quiet
from .store import Store

log = logging.getLogger("code_review")

EVERY = 3600  # seconds
TROUBLE = 3 * 3600  # how long the account may go unchecked before we say so


class AccountWatch:
    """Without a `person`, whose login can see the account, it does nothing."""

    def __init__(self, config: Config, store: Store, outbox: Outbox, person: account.Account | None = None):
        self.config, self.store, self.outbox, self.person = config, store, outbox, person
        self._next = 0.0

    def look(self) -> None:
        """Every hour: a running codespace and a repository that became public can't wait for the weekly check."""
        now = time.time()
        if self.person is None or now < self._next:
            return
        self._next = now + EVERY
        try:
            spaces, repos = self.person.codespaces(), self.person.repositories()
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            self._trouble(account.why(error), now)
            return
        self.store.forget("trouble", "account")
        self._codespaces(spaces, now)
        self._visibility(repos, now)

    def report(self, due: str, channel: str = "") -> None:
        """The weekly check. A healthy account gets no message."""
        if self.person is None:
            return
        now, c = time.time(), self.config
        kept = self.store.kept_codespaces(now)
        lines = account.inspect(self.person, now, c.idle_days, c.actions_minutes, set(c.scheduled), kept)
        if lines:
            shown = lines[:25] + ([f"and {len(lines) - 25} more"] if len(lines) > 25 else [])
            text = "Weekly check of the GitHub account\n" + "\n".join(f"- {line}" for line in shown)
            self._tell(f"account check {due}", text, channel)

    def retain(self, name: str, days: int, agent: str) -> str:
        """Leave a codespace alone for some days. Returns the answer for the agent."""
        if self.person is None:
            return "I have no login that can see codespaces."
        if not 1 <= days <= 90:
            return "Give a number of days from 1 to 90."
        if name not in {c["name"] for c in self.person.codespaces()}:
            return f"There is no codespace {name}."
        until = time.time() + days * account.DAY
        self.store.keep_codespace(name, until, agent)
        return f"I won't warn about {name} until {time.strftime('%b %-d, %Y', time.localtime(until))}."

    def _trouble(self, reason: str, now: float) -> None:
        log.warning("the GitHub account could not be checked: %s", reason)
        since = self.store.notice("trouble", "account", "failing", now)
        if now - since >= TROUBLE:
            text = f"I can't check the GitHub account for running codespaces. {reason}. I keep trying every hour."
            self._tell(f"account trouble {int(since)}", text)

    def _codespaces(self, spaces: list[dict], now: float) -> None:
        kept = self.store.kept_codespaces(now)
        running = {c["name"]: c for c in spaces if c["running"] and c["name"] not in kept}
        for name, c in running.items():
            since = self.store.notice("codespace", name, "running", now)
            day = int((now - since) // account.DAY)  # said again every day that it runs
            text = (
                f"A codespace is running: `{quiet(name)}` of {quiet(c['repo'])}. Stop it at "
                f"https://github.com/codespaces if nobody needs it. {c['unsaved']} To stop these warnings, send me: "
                f"retain codespace {quiet(name)} <days>"
            )
            self._tell(f"codespace {name} {int(since)} {day}", text)
        for name in self.store.noticed("codespace").keys() - running.keys():
            self.store.forget("codespace", name)

    def _visibility(self, repos: list[dict], now: float) -> None:
        known = self.store.noticed("visibility")
        for repo in repos:
            name = repo["full_name"]
            value = repo.get("visibility") or ("private" if repo["private"] else "public")
            if known.get(name, value) != value:
                text = f"{quiet(name)} changed from {known[name]} to {value} on GitHub. Was that meant to happen?"
                self._tell(f"visibility {name} {int(now)}", text)
                self.store.forget("visibility", name)
            self.store.notice("visibility", name, value, now)

    def _tell(self, key: str, text: str, channel: str = "") -> None:
        about = {"agent": None, "application": self.config.account_application, "channel": channel}
        self.outbox.add(key, "relay", {"text": text, **about})
