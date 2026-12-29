"""The weekly look for forgotten work: old branches, worktrees and pull requests on GitHub and on every host.

It reports and never deletes anything."""

import calendar
import json
import pathlib
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

from .report import quiet

SCAN = pathlib.Path(__file__).with_name("scan.py")
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DAY = 24 * 3600


def last_due(schedule: str, now: float) -> float:
    """The newest time not after `now` that fits a schedule such as `Sun 22:00`, in local time."""
    day, clock = schedule.split()
    hour, minute = map(int, clock.split(":"))
    today = time.localtime(now)
    back = (today.tm_wday - DAYS.index(day)) % 7
    for days in (back, back + 7):
        due = time.mktime((today.tm_year, today.tm_mon, today.tm_mday - days, hour, minute, 0, 0, 0, -1))
        if due <= now:
            break
    return due


def on_host(host: str, *command: str, text: str = "") -> str:
    """Run a command here or over SSH. Raises OSError with a short reason."""
    if host != socket.gethostname():
        command = ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, *command)
    try:
        done = subprocess.run(
            command, check=False, input=text, capture_output=True, encoding="utf-8", timeout=120
        )
    except subprocess.TimeoutExpired:
        raise OSError("took too long") from None
    if done.returncode:
        last = (done.stderr.strip().splitlines() or ["no reason given"])[-1]
        raise OSError(
            "can't be reached" if done.returncode == 255 else f"the check failed there: {last[:200]}"
        )
    return done.stdout


def scan(hosts: list[str], kept: dict[str, list]) -> tuple[dict[str, dict], dict[str, str]]:
    """What every host has, and why some have no answer."""
    text = f"{SCAN.read_text()}\n\nmain(json.loads({json.dumps(kept)!r}))\n"

    def one(host):
        try:
            return json.loads(on_host(host, "python3", "-I", "-", text=text))
        except (OSError, ValueError) as error:
            return str(error)

    with ThreadPoolExecutor(max(len(hosts), 1)) as pool:
        answers = dict(zip(hosts, pool.map(one, hosts), strict=True))
    return (
        {h: a for h, a in answers.items() if isinstance(a, dict)},
        {h: a for h, a in answers.items() if isinstance(a, str)},
    )


def candidates(repo, base, pulls, remote, hosts, pushed, now, days) -> list[dict]:
    """Everything of one repository that nobody has touched for `days`.

    `remote` lists the branches on GitHub, `hosts` is what `scan` found, and `pushed` says whether a commit is on GitHub.
    """
    old, out = now - days * DAY, []
    open_branches = {p["head"]["ref"] for p in pulls}
    kept = {b["name"] for b in remote if b["kept"]}

    def add(where, what, name, at, risk="", sha=""):
        out.append({"where": where, "what": what, "name": name, "at": at, "risk": risk, "sha": sha})

    for p in pulls:
        at = calendar.timegm(time.strptime(p["updated_at"], "%Y-%m-%dT%H:%M:%SZ"))
        if at < old and p["head"]["ref"] not in kept:
            add("GitHub", "pull request", f"#{p['number']}", at)
    for b in remote:
        if b["name"] != base and b["name"] not in open_branches and b["at"] < old and not b["kept"]:
            risk = "" if b["merged"] else f"not merged, last commit by {b['author']}"
            add("GitHub", "branch", b["name"], b["at"], risk, b["sha"])
    for host, found in hosts.items():
        for clone in (c for c in found["clones"] if c["repo"] == repo):
            keep = {b["name"] for b in clone["branches"] if b["kept"]}
            used = {t["branch"] for t in clone["worktrees"] if t["used"]}

            def place(path, host=host, home=found["home"]):
                return f"{host}:{path.replace(home, '~', 1)}"

            for t in clone["worktrees"]:
                if t["missing"]:
                    add(
                        place(t["path"]),
                        "worktree",
                        t["branch"] or t["sha"][:7],
                        t["at"],
                        "its folder is gone",
                    )
                elif t["dirty"] and t["at"] < old and not t["used"] and t["branch"] not in keep:
                    risk = f"{t['dirty']} uncommitted file{'s' * (t['dirty'] != 1)}"
                    add(place(t["path"]), "worktree", t["branch"] or t["sha"][:7], t["at"], risk)
            for b in clone["branches"]:
                alone = sum(not pushed(sha) for sha in b["alone"])
                if b["at"] >= old or b["kept"] or b["name"] in open_branches | used and not alone:
                    continue
                if b["name"] == base and not alone:
                    continue
                risk = (
                    f"{alone} commit{'s' * (alone != 1)} not on GitHub, last by {b['author']}"
                    if alone
                    else ""
                )
                add(place(clone["path"]), "branch", b["name"], b["at"], risk, b["sha"])
    return out


def describe(repo: str, items: list[dict], missing: dict[str, str], setting: str) -> str:
    """The Relay post, or nothing if there is nothing to say."""
    lines = []
    for host, why in missing.items():
        lines.append(f"- {host} {quiet(why)}, so this list lacks whatever is there.")
    if setting:
        lines.append(f"- {setting}")
    for i in items:
        since = time.strftime("%b %-d", time.localtime(i["at"])) if i["at"] else "an unknown day"
        risk = i["risk"] or "nothing would be lost"
        lines.append(
            f"- {quiet(i['where'])}: {i['what']} `{quiet(i['name'])}`, idle since {since}, {quiet(risk)}"
        )
    if not lines:
        return ""
    shown = lines[:25] + ([f"- and {len(lines) - 25} more in the attached file"] if len(lines) > 25 else [])
    end = (
        "\nFor each one, please finish it, delete it once nothing would be lost, or keep it by sending me: "
        f"retain {repo.split('/')[1]} <branch>"
        if items
        else ""
    )
    return f"Weekly check of {repo}\n" + "\n".join(shown) + end
