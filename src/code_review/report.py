"""The texts for GitHub and Relay. Findings can quote anyone's code, so nothing in them may mention anybody."""

from .origin import OURS

VERDICTS = {"clear": "Clear", "changes_requested": "Changes requested"}


def quiet(text: str) -> str:
    """Break every @mention without changing how it reads."""
    return text.replace("@", "@\u200b")


def markdown(
    repo: str, pr: int | None, number: int, sha: str, verdict: str, summary: str, findings: list[dict]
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
            f"### {item['id']} ({item['severity']}): {quiet(item['title'])}\n\n"
            f"- **Where:** {quiet(item['location'])}\n- **Evidence:** {quiet(item['evidence'])}\n"
            f"- **Impact:** {quiet(item['impact'])}\n- **Suggested fix:** {quiet(item['fix'])}"
        )
    if not findings:
        parts.append("None.")
    return "\n\n".join(parts) + "\n"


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
) -> str:
    """The Relay post. Only `mention` can notify anyone."""
    if origin != OURS:
        next_step = (
            "This PR is from someone else, so it is only reviewed. It won't be fixed or merged automatically."
        )
    elif verdict == "clear" and not merge:
        next_step = "Merging is off for this project, so it stays open."
    elif verdict == "clear":
        next_step = "It will be merged automatically once the other checks pass."
    else:
        next_step = "Push the fix to this PR to start another round."
    short = quiet(" ".join(summary.split())) if origin == OURS else "The report is on the PR."
    short = short if len(short) <= 600 else short[:600] + "…"
    head = " · ".join(part for part in (mention, f"{repo} #{pr}", f"Round {number}", f"`{sha[:7]}`") if part)
    return f"{head}\n{VERDICTS[verdict]}. {short}\n{next_step}\nhttps://github.com/{repo}/pull/{pr}"


def full(repo: str, branch: str, sha: str, verdict: str, summary: str, findings: list[dict]) -> str:
    """The Relay post about a review of a whole repository."""
    counts = [
        f"{n} {severity}"
        for severity in ("critical", "high", "medium", "low")
        if (n := sum(f["severity"] == severity for f in findings))
    ]
    short = quiet(" ".join(summary.split()))
    short = short if len(short) <= 600 else short[:600] + "…"
    next_step = (
        "Please go through the attached findings and see that each one is fixed in a PR or answered. "
        "The next full review checks them again."
        if findings
        else "Nothing to do."
    )
    return f"Full review of {repo} {branch} at `{sha[:7]}`\nOpen findings: {', '.join(counts) or 'none'}. {short}\n{next_step}"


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
