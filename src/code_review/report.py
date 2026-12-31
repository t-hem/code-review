"""The texts for GitHub and Relay. Findings can quote anyone's code, so nothing in them may mention anybody."""

from .origin import OURS

VERDICTS = {"clear": "Clear", "changes_requested": "Changes requested"}


def sort_of(finding: dict) -> str:
    """Its severity, and its kind if that isn't the usual one."""
    return finding["severity"] + (" quality" if finding.get("kind") == "quality" else "")


def quiet(text: str) -> str:
    """Break every @mention without changing how it reads."""
    return text.replace("@", "@\u200b")


def markdown(
    repo: str,
    pr: int | None,
    number: int,
    sha: str,
    verdict: str,
    summary: str,
    findings: list[dict],
    accepted: list[dict] = (),
) -> str:
    where = f"{repo} #{pr}" if pr else repo
    parts = [
        f"# {where}, round {number}",
        f"**{VERDICTS[verdict]}** at `{sha}`",
        quiet(summary),
        "## Open findings",
    ]
    for item in findings:
        parts.append(
            f"### {item['id']} ({sort_of(item)}): {quiet(item['title'])}\n\n"
            f"- **Where:** {quiet(item['location'])}\n- **Evidence:** {quiet(item['evidence'])}\n"
            f"- **Impact:** {quiet(item['impact'])}\n- **Suggested fix:** {quiet(item['fix'])}"
            + (
                f"\n- **Still open because:** {quiet(item['kept_because'][-1])}"
                if item.get("kept_because")
                else ""
            )
        )
    if not findings:
        parts.append("None.")
    if accepted:
        parts.append("## Accepted risks")
        parts += [f"- {risk(r)}" for r in accepted]
    return "\n\n".join(parts) + "\n"


def risk(r: dict) -> str:
    """One accepted risk. The ID of who accepted it becomes a name on the way out."""
    reason = quiet(r["reason"])
    return f"{r['id']} ({r['severity']}): {quiet(r['title'])}. Accepted by {r['agent']}: {reason}"


def risks(owner: str, projects: dict[str, list[dict]], since: float) -> str:
    """The weekly post about problems left alone on purpose, or nothing if there are none. New ones come first."""
    every = [(repo, r) for repo, found in projects.items() for r in found]
    if not every:
        return ""
    new = [(repo, r) for repo, r in every if r["at"] > since]
    old = [(repo, r) for repo, r in every if r["at"] <= since]
    lines = [
        f"@{owner} Accepted risks: {len(every)} known defects left alone on purpose, {len(new)} of them new"
    ]
    if new:
        lines += ["New this week:", *(f"- {repo} {risk(r)}" for repo, r in new[:15])]
    if old:
        lines += ["From before:"]
        lines += [f"- {repo} {r['id']} ({r['severity']}): {quiet(r['title'])}" for repo, r in old[:25]]
    if (left := len(new[15:]) + len(old[25:])) > 0:
        lines.append(f"- and {left} more")
    lines.append("The web page lists all of them and can reopen one.")
    return "\n".join(lines)


def comment(report: str, key: str) -> str:
    """The pull request comment. The hidden key lets us find it again after an unclear answer."""
    return f"{report[:60000]}\n<!-- {key} -->"


def post(
    mention: str,
    repo: str,
    pr: int,
    number: int,
    sha: str,
    verdict: str,
    summary: str,
    origin: str,
    merge: bool = True,
    holding: list[dict] = (),
    waits_for: str = "",
) -> str:
    """The Relay post. `holding` are the findings that keep the pull request from merging. `waits_for` is the owner's name
    when the pull request is paused, so that neither a push nor an explanation gets another round. Only `mention` can notify anyone."""
    if origin != OURS:
        next_step = (
            "This PR is from someone else, so it is only reviewed. It won't be fixed or merged automatically."
        )
    elif verdict == "clear" and not merge:
        next_step = "Merging is off for this project, so it stays open."
    elif verdict == "clear":
        next_step = "It will be merged automatically once the other checks pass."
    else:
        names = ", ".join(f"{f['id']} ({sort_of(f)})" for f in holding)
        it = f"{repo.split('/')[1]}#{pr}"
        next_step = f"These hold the merge: {names}. "
        if waits_for:
            next_step += f"New pushes and explanations wait until {waits_for} allows more rounds."
        else:
            next_step += (
                "Fix them on this branch and push. If the code is right as it is, send me: "
                f"explain {it} <finding> <why>"
            )
        if any(f["severity"] == "medium" for f in holding):
            next_step += f"\nA medium one can also wait for another PR: later {it} <finding> <reason>"
    short = quiet(" ".join(summary.split())) if origin == OURS else "The report is on the PR."
    short = short if len(short) <= 600 else short[:600] + "…"
    head = " · ".join(part for part in (mention, f"{repo} #{pr}", f"Round {number}", f"`{sha[:7]}`") if part)
    return f"{head}\n{VERDICTS[verdict]}. {short}\n{next_step}\nhttps://github.com/{repo}/pull/{pr}"


def full(
    repo: str,
    branch: str,
    sha: str,
    verdict: str,
    summary: str,
    findings: list[dict],
    accepted: list[dict] = (),
    since: float = 0,
    base: str = "",
) -> str:
    """The Relay post about a review of a whole repository. Risks can only be accepted for its `base` branch, since every
    branch numbers its findings from 1."""
    counts = [
        f"{n} {severity}"
        for severity in ("critical", "high", "medium", "low")
        if (n := sum(f["severity"] == severity for f in findings))
    ]
    short = quiet(" ".join(summary.split()))
    short = short if len(short) <= 600 else short[:600] + "…"
    next_step = (
        "Please go through the attached findings and see that each one is fixed in a PR. The next full review checks them "
        "again."
        if findings
        else "Nothing to do."
    )
    if findings and branch == base:
        next_step += (
            f" To leave one alone on purpose, send me: accept risk {repo.split('/')[1]} <finding> <reason>"
        )
    lines = [
        f"Full review of {repo} {branch} at `{sha[:7]}`",
        f"Open findings: {', '.join(counts) or 'none'}",
    ]
    if accepted:
        new = [r for r in accepted if r["at"] > since]
        lines.append(f"Accepted risks: {len(accepted)}, {len(new)} of them new")
        lines += [f"- {risk(r)}" for r in new[:10]]
    return "\n".join([*lines, short, next_step])


def incident(
    number: int,
    repo: str,
    base: str,
    old: str,
    new: str,
    commits: list[dict],
    rewritten: bool,
    owner: str,
) -> str:
    """The Relay post about a change that reached the base branch without review."""
    if rewritten:
        what = f"The history of {repo} {base} was rewritten: it moved from `{old[:7]}` to `{new[:7]}`."
    else:
        what = f"{repo} {base} changed without review, from `{old[:7]}` to `{new[:7]}`:"
    lines = [f"- `{c['sha'][:7]}` {quiet(c['subject'][:100])} ({quiet(c['author'])})" for c in commits[:10]]
    if len(commits) > 10:
        lines.append(f"- and {len(commits) - 10} more")
    end = (
        "Do you know who did this and why? Changes belong in a PR. Nothing was reverted. "
        f"{owner} can close this by sending me: accept incident {number}"
    )
    return "\n".join([f"Incident {number}. {what}", *lines, end])


def people(accepted: list[dict]) -> list[str]:
    """The agents who accepted these, to be shown by name. Relay's IDs for agents start with agt_. A person's ID can be an
    ordinary word, and replacing that would change the text around it."""
    return sorted({r["agent"] for r in accepted if r["agent"].startswith("agt_")})
