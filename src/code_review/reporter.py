"""Says what became of a review: in Relay, as a comment and a check on GitHub. Everything goes through the outbox."""

import time

from .config import Config, Project
from .github import GitHub
from .origin import OURS
from .outbox import Outbox
from .report import comment, full, markdown, people, post
from .store import PAUSE_AT, Store
from .weekly import last_week

SAY_WAITING_AFTER = 3600  # how long a round may find no reviewer before we say so
TELL_CONTACT_AT = 3  # unsuccessful rounds


class Reporter:
    def __init__(self, config: Config, store: Store, outbox: Outbox, github: GitHub):
        self.config, self.store, self.outbox, self.github = config, store, outbox, github

    def round(self, project: Project, review, round_) -> None:
        """The result of a round of a pull request."""
        repo, pr, number, state = project.repo, review["pr"], round_["number"], round_["state"]
        if state == "failed":
            title = text = "The review could not be completed"
            said = f"{repo} #{pr} · Round {number}: {title}. The PR stays blocked."
            self._tell(project, review, f"r{number}", said)
        else:
            title = "Clear" if state == "clear" else "Changes requested"
            text = self._result(project, review, round_)
            if state == "changes_requested" and review["origin"] == OURS:
                self._escalate(project, review, number)
        check_id = round_["check_id"]
        if check_id is None:  # cancelled when the PR was closed, and now it is open again
            check_id = self.github.start_check(repo, round_["sha"])
            self.store.set_check(round_["id"], check_id)
        check = {"repo": repo, "check": check_id, "passed": state == "clear", "title": title, "summary": text}
        self.outbox.add(f"check {repo}#{pr} r{number}", "check", check)
        self.store.mark_reported(round_["id"])

    def full(self, project: Project, review, round_) -> None:
        """The result of a review of a whole repository."""
        repo, branch, number = project.repo, review["branch"], round_["number"]
        what = f"full review {number}"
        channel = self.config.weekly_channel if round_["weekly"] else ""
        if round_["state"] == "failed":
            text = (
                f"The full review of {repo} {branch} could not be completed. Start it again on the web page."
            )
            self._tell(project, review, what, text, channel=channel)
        else:
            findings, accepted = self.store.open_findings(review["id"]), self.store.accepted(repo)
            result = (round_["sha"], round_["state"], round_["summary"], findings, accepted)
            self._tell(
                project,
                review,
                what,
                full(repo, branch, *result, last_week(self.config), project.base),
                file=markdown(repo, None, number, *result),
                name=f"{repo.split('/')[1]}-full-review-{review['id']}-{number}.md",
                channel=channel,
                people=people(accepted),
            )
        self.store.mark_reported(round_["id"])

    def external(self, project: Project, review) -> None:
        """Somebody else opened a pull request."""
        repo, number, on = project.repo, review["pr"], self.config.external
        next_step = (
            f"Each push gets a review, up to {self.config.external_per_day} a day for all such PRs together."
            if on
            else "It isn't reviewed for now."
        )
        text = (
            f"{repo} #{number} was opened by someone else. {next_step} It is never merged automatically.\n"
            f"https://github.com/{repo}/pull/{number}"
        )
        self._tell(project, review, "external, reviewed" if on else "external", text, to_author=False)

    def waiting(self, project: Project, review, round_) -> None:
        """No reviewer has started. Only said once that has lasted a while."""
        if time.time() - round_["created"] > SAY_WAITING_AFTER:
            subject = f"#{review['pr']}" if review["pr"] else review["branch"]
            text = (
                f"{project.repo} {subject}: round {round_['number']} is still waiting for a reviewer, because Switchboard "
                "doesn't start one. I keep trying, so nobody needs to push or start it again."
            )
            self._tell(project, review, f"waiting r{round_['number']}", text)

    def conflict(self, project: Project, review, sha: str) -> None:
        text = (
            f"{project.repo} #{review['pr']} is clear but conflicts with {project.base}. Update the branch and push; "
            "it is then reviewed again."
        )
        self._tell(project, review, f"conflict {sha[:12]}", text)

    def refused(self, project: Project, review, sha: str, why: Exception) -> None:
        text = f"{project.repo} #{review['pr']} is clear, but GitHub refused to merge it: {why}"
        self._tell(project, review, f"refused {sha[:12]}", text)

    def merged(self, project: Project, review, sha: str, carried: list[str]) -> None:
        """`carried` names the findings that moved to the full review."""
        text = (
            f"{project.repo} #{review['pr']} is merged into {project.base} as `{sha[:7]}`. "
            "Update your checkout, and restart what runs from it if needed. Code Review doesn't deploy."
        )
        if carried:
            text += f" What was left for later is now in the project's full review, as {', '.join(carried)}."
        if left := [f"{f['id']} ({f['severity']})" for f in self.store.open_findings(review["id"])]:
            text += f" Still open from the review, for a follow-up PR: {', '.join(left)}."
        self._tell(project, review, "merged", text)

    def cancel_checks(self, project: Project) -> None:
        """End the checks on GitHub that no result will end: of a commit replaced during its review, and of a pull request
        closed before the result. If that one is opened again, it gets a new check."""
        for round_ in self.store.stray_checks(project.repo):
            why = "A newer commit replaced this one, or the PR was closed."
            check = {"repo": project.repo, "check": round_["check_id"], "passed": None}
            check |= {"title": "Cancelled", "summary": why}
            self.outbox.add(f"check {round_['check_id']} cancelled", "check", check)
            self.store.set_check(round_["id"], None)

    def _tell(
        self,
        project: Project,
        review,
        what: str,
        text: str,
        to_author: bool = True,
        file: str = "",
        name: str = "",
        channel: str = "",
        people: list[str] = (),
    ) -> None:
        """Queue a Relay post. `what` names it, so that the same one again changes nothing. `file` is the text of an
        attachment called `name`. Without a `channel` it goes to the usual one. `people` are IDs in the text to replace
        by names."""
        payload = {
            "text": text,
            "agent": self.store.author(project.repo, review["pr"]) if to_author else None,
            "application": project.application,
        }
        extra = {"file": file, "name": name, "channel": channel, "people": list(people)}
        payload |= {key: value for key, value in extra.items() if value}
        subject = f"#{review['pr']}" if review["pr"] else f" {review['branch']}"
        self.outbox.add(f"{project.repo}{subject} {what}", "relay", payload)

    def _result(self, project: Project, review, round_) -> str:
        """Post it and comment on the pull request. Returns the report."""
        repo, pr, number, ours = project.repo, review["pr"], round_["number"], review["origin"] == OURS
        result = (number, round_["sha"], round_["state"], round_["summary"])
        findings, holding = self.store.open_findings(review["id"]), self.store.unanswered(review["id"])
        text = markdown(repo, pr, *result, findings)
        key = f"code-review {repo}#{pr} r{number}"
        body = {"repo": repo, "pr": pr, "body": comment(text, key), "key": key}
        self.outbox.add(f"comment {key}", "comment", body)
        said = post(
            "",
            repo,
            pr,
            *result,
            review["origin"],
            project.merge,
            [f for f in findings if f["id"] in holding],
            self.config.owner if self.store.paused(review["id"]) else "",
        )
        # A stranger's code may have shaped the report, and agents read Relay. So it stays on GitHub.
        file = {"file": text, "name": f"{repo.split('/')[1]}-pr-{pr}-round-{number}.md"} if ours else {}
        self._tell(project, review, f"r{number}", said, to_author=ours, **file)
        return text

    def _escalate(self, project: Project, review, number: int) -> None:
        """Too many rounds without passing: first the project's contact hears of it, then the owner decides."""
        tries, pr = self.store.unsuccessful(review["id"]), f"{project.repo} #{review['pr']}"
        if tries == TELL_CONTACT_AT:
            text = (
                f"{pr} has had {tries} rounds without passing. Please look at the open findings with the author: fix them, "
                "make the PR smaller, or show why a finding is wrong. "
                f"After {PAUSE_AT} such rounds it waits for {self.config.owner}."
            )
            self._tell(project, review, f"stuck r{number}", text, to_author=False)
        elif tries == PAUSE_AT:
            text = (
                f"@{self.config.owner} {pr} has had {tries} rounds without passing, so new pushes to it aren't reviewed for now. "
                "To allow more rounds, use the button on its web page or send me: "
                f"continue {project.repo.split('/')[1]}#{review['pr']}"
            )
            self._tell(project, review, f"paused r{number}", text)
