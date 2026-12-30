"""What the GitHub account has running or lying about that costs something or that nobody meant to have.

It uses a personal token that can only read, since GitHub shows a person's codespaces and billing to nobody else, the
App included. It reports and never stops or deletes anything: even a forgotten codespace can hold unsaved work."""

import re
import time
from datetime import UTC, datetime

import httpx

from .report import quiet

DAY = 24 * 3600
STOPPED = {"Shutdown", "Archived", "Failed", "Unavailable"}
GONE = {"Deleted", "Moved"}
LARGER = re.compile(r"\b([4-9]|\d\d+)[- ]?core|gpu|large", re.IGNORECASE)  # the ordinary ones have 1 to 3
REPEATS = 5  # runs a week that tested what another run had already tested


class Account:
    def __init__(self, token: str, transport=None):
        self.http = httpx.Client(
            base_url="https://api.github.com",
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Authorization": f"Bearer {token}",
            },
            timeout=30,
            transport=transport,
        )

    def codespaces(self) -> list[dict]:
        """Each codespace, and whether it is running. A state we don't know counts as running."""
        return [
            {
                "name": c["name"],
                "repo": c["repository"]["full_name"],
                "running": c["state"] not in STOPPED,
                "unsaved": _unsaved(c.get("git_status") or {}),
                "used": c.get("last_used_at") or "",
                "until": c.get("retention_expires_at") or "",
            }
            for c in self._pages("/user/codespaces", "codespaces")
            if c["state"] not in GONE
        ]

    def repositories(self) -> list[dict]:
        return self._pages("/user/repos?affiliation=owner")

    def runs(self, repo: str, since: float) -> list[dict]:
        return self._pages(f"/repos/{repo}/actions/runs?created=>={_day(since)}", "workflow_runs")

    def artifacts(self, repo: str) -> list[dict]:
        return self._pages(f"/repos/{repo}/actions/artifacts", "artifacts")

    def usage(self, since: float, now: float) -> list[dict]:
        """What was used from the day of `since` on, by day, kind and repository."""
        login = self._get("/user")["login"]
        months = {time.gmtime(at)[:2] for at in (since, now)}
        items = [
            item
            for year, month in sorted(months)
            for item in self._get(f"/users/{login}/settings/billing/usage?year={year}&month={month}").get(
                "usageItems", []
            )
        ]
        return [i for i in items if i["date"][:10] >= _day(since)]

    def _get(self, path: str):
        return self.http.get(path).raise_for_status().json()

    def _pages(self, path: str, field: str | None = None) -> list[dict]:
        items, joiner = [], "&" if "?" in path else "?"
        for page in range(1, 11):  # GitHub lists no more than 1000 runs
            data = self._get(f"{path}{joiner}per_page=100&page={page}")
            batch = data[field] if field else data
            items += batch
            if len(batch) < 100:
                break
        return items


def _day(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d")


def _unsaved(git: dict) -> str:
    """Work that deleting it would lose, as far as GitHub knows."""
    found = [
        word
        for key, word in (("has_uncommitted_changes", "uncommitted"), ("has_unpushed_changes", "unpushed"))
        if git.get(key)
    ]
    return f"It has {' and '.join(found)} changes." if found else "Check it for unsaved work first."


def why(error: Exception) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        code = error.response.status_code
        if code in (401, 403):
            return f"GitHub refused ({code}), so the token may have expired or lack a permission"
        return f"GitHub answered {code}"
    return (
        f"GitHub can't be reached ({type(error).__name__})"
        if isinstance(error, httpx.HTTPError)
        else (f"its answer was not as expected ({type(error).__name__})")
    )


def inspect(
    account: Account, now: float, days: int, minutes: int, scheduled: set[str], kept: set[str]
) -> list[str]:
    """The lines of the weekly report. What could not be looked at gets a line too, so that silence means healthy."""
    lines, week = [], now - 7 * DAY

    def part(what: str, look) -> None:
        try:
            lines.extend(look())
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            lines.append(f"Incomplete: {what} could not be checked. {why(error)}.")

    listed: set[str] | None = None  # the repositories with a codespace, once GitHub has told us

    def codespaces():
        nonlocal listed
        spaces = account.codespaces()
        listed = {c["repo"].split("/")[-1] for c in spaces}
        for c in spaces:
            if c["name"] not in kept:
                state = "is running" if c["running"] else "is stopped, but its storage still counts"
                used = f", last used {c['used'][:10]}" if c["used"] else ""
                end = f" GitHub deletes it on {c['until'][:10]}." if c["until"] else ""
                yield (
                    f"Codespace `{quiet(c['name'])}` of {quiet(c['repo'])} {state}{used}. {c['unsaved']}{end} "
                    f"To keep it, send me: retain codespace {quiet(c['name'])} <days>"
                )

    def usage():
        used, billed = 0.0, 0.0
        larger: dict[tuple[str, str], float] = {}
        stored = set()
        for item in account.usage(week, now):
            billed += item.get("netAmount") or 0
            if item["product"].lower() == "codespaces" and item["date"][:10] == _day(now):
                stored.add(item.get("repositoryName") or "unknown")
            if item["product"].lower() == "actions" and item["unitType"].lower().startswith("minute"):
                used += item["quantity"]
                if LARGER.search(item["sku"]):
                    key = (item.get("repositoryName") or "unknown", item["sku"])
                    larger[key] = larger.get(key, 0) + item["quantity"]
        if billed >= 0.005:
            yield f"GitHub charged ${billed:.2f} in the last 7 days, after what is free."
        if used > minutes:
            yield f"Actions ran for {used:.0f} minutes in the last 7 days, more than the {minutes} set as normal."
        for repo in sorted(stored - listed) if listed is not None else ():
            yield (
                f"GitHub counted Codespaces use for {quiet(repo)} today, but lists no codespace there. It is fine if one "
                "was deleted today. Otherwise look at https://github.com/codespaces."
            )
        for (repo, sku), n in larger.items():
            yield f"{quiet(repo)} used a larger runner, which is never free: {quiet(sku)}, {n:.0f} minutes."

    def actions(repo: str):
        runs: dict[tuple, list[str]] = {}
        planned = set()
        for run in account.runs(repo, week):
            if run["event"] == "schedule":
                planned.add(run["name"])
            else:
                runs.setdefault((run["name"], run["head_sha"]), []).append(run["event"])
        for name in sorted(planned):
            if f"{repo}: {name}" not in scheduled:
                yield f"Workflow `{quiet(name)}` of {quiet(repo)} runs on a schedule that isn't listed as expected."
        repeats = sum(len(events) - 1 for events in runs.values() if len(set(events)) > 1)
        if repeats >= REPEATS:
            yield f"{quiet(repo)} ran a workflow {repeats} times on a commit that another trigger had already run it on."
        old = [
            a
            for a in account.artifacts(repo)
            if not a["expired"] and a["created_at"][:10] < _day(now - days * DAY)
        ]
        if old:
            size = sum(a["size_in_bytes"] for a in old) / 1e6
            yield f"{quiet(repo)} stores {len(old)} workflow artifacts older than {days} days ({size:.0f} MB)."

    def repositories():
        for repo in account.repositories():
            if not repo.get("archived"):
                part(
                    f"Actions of {quiet(repo['full_name'])}",
                    lambda name=repo["full_name"]: list(actions(name)),
                )
        return []

    part("Codespaces", lambda: list(codespaces()))
    part("billing", lambda: list(usage()))
    part("the list of repositories", repositories)
    return lines
