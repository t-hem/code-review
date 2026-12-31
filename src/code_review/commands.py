"""What agents and the owner can ask for in a direct message. `relay` reads the message, this carries it out."""

import httpx

from .account_watch import AccountWatch
from .config import Config, Project
from .github import GitHub
from .origin import OURS
from .store import Refused, Store
from .weekly import Weekly


class Commands:
    def __init__(
        self, config: Config, store: Store, github: GitHub, weekly: Weekly, account_watch: AccountWatch
    ):
        self.config, self.store, self.github = config, store, github
        self.weekly, self.account_watch = weekly, account_watch
        self.about_a_project = {
            "open": self._open,
            "register": self._register,
            "explain": self._explain,
            "later": self._later,
            "accept risk": self._accept_risk,
            "retain": weekly.retain,
            "continue": self._continue,
        }

    def run(self, agent: str, name: str, repo: str, rest: str) -> str:
        """One command as `relay.parse` returns it, already known to come from this agent. Returns the answer for it."""
        if name == "accept":
            return self._accept_incident(agent, int(rest))
        if name == "retain" and repo.lower() == "codespace":
            return self._retain_codespace(agent, rest)
        project = self._project(repo)
        if project is None:
            return f"I don't review {repo}. I review: " + ", ".join(p.repo for p in self.config.projects)
        return self.about_a_project[name](project, rest, agent)

    def _project(self, name: str) -> Project | None:
        """By its full name, or without the owner."""
        name = name.lower()
        fits = (p for p in self.config.projects if name in (p.repo.lower(), p.repo.split("/")[1].lower()))
        return next(fits, None)

    def _accept_incident(self, agent: str, number: int) -> str:
        if agent != self.config.owner:
            return f"Only {self.config.owner} can accept a change that skipped review."
        done = self.store.accept_incident(number)
        return f"Incident {number} is closed." if done else f"There is no open incident {number}."

    def _retain_codespace(self, agent: str, rest: str) -> str:
        name, *days = rest.split()
        if len(days) != 1 or not days[0].isdecimal():
            return "Say for how many days: retain codespace <name> <days>"
        return self.account_watch.retain(name, int(days[0]), agent)

    def _open(self, project: Project, rest: str, agent: str) -> str:
        repo, base = project.repo, project.base
        branch, _, title = rest.partition(" ")
        if branch == base:
            return f"Push your work to its own branch, not {base}."
        try:
            number = self.github.open_pull(repo, branch, base, title or branch, "")["number"]
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 422:
                raise
            known = [p for p in self.github.pulls(repo) if p["head"].get("ref") == branch]
            if known:  # asked before, or opened by hand
                return self._register(project, str(known[0]["number"]), agent)
            return f"GitHub refused. Is {branch} pushed, and does it have commits that {base} lacks?"
        self.store.set_author(repo, number, agent)
        return f"Opened https://github.com/{repo}/pull/{number}. The review starts by itself. Don't merge it."

    def _register(self, project: Project, rest: str, agent: str) -> str:
        subject = f"{project.repo} #{rest}"
        if self.github.pull(project.repo, int(rest))["state"] != "open":
            return f"{subject} isn't open."
        author = self.store.author(project.repo, int(rest))
        if author and author != agent:
            return f"{subject} already belongs to {author}."
        self.store.set_author(project.repo, int(rest), agent)
        return f"You will hear about {subject}."

    def _continue(self, project: Project, rest: str, agent: str) -> str:
        if agent != self.config.owner:
            return f"Only {self.config.owner} can allow more rounds."
        subject, review = f"{project.repo} #{rest}", self.store.review_of(project.repo, int(rest))
        if not review or not self.store.paused(review["id"]):
            return f"{subject} isn't paused."
        self.store.resume(review["id"])
        return f"{subject} is reviewed again from its next push, or now if it already has one."

    def _accept_risk(self, project: Project, rest: str, agent: str) -> str:
        finding, reason = rest.split(maxsplit=1)
        finding, whole = finding.upper(), self.store.full_review_of(project.repo, project.base)
        if not whole or not self.store.accept_risk(whole["id"], int(finding[3:]), agent, reason[:1000]):
            return f"The full review of {project.repo} {project.base} has no open finding {finding}."
        return (
            f"{finding} of {project.repo} is an accepted risk now. Reviewers leave it alone, and "
            f"{self.config.owner} sees it with your reason in the weekly report."
        )

    def _explain(self, project: Project, rest: str, agent: str) -> str:
        return self._answer(project, rest, agent, later=False)

    def _later(self, project: Project, rest: str, agent: str) -> str:
        return self._answer(project, rest, agent, later=True)

    def _answer(self, project: Project, rest: str, agent: str, later: bool) -> str:
        pr, finding, reason = rest.split(maxsplit=2)
        subject, finding = f"{project.repo} #{pr}", finding.upper()
        review = self.store.review_of(project.repo, int(pr))
        if not review or review["state"] != "open" or review["origin"] != OURS:
            return f"I'm not reviewing {subject}."
        author = self.store.author(project.repo, int(pr))
        if agent not in (self.config.owner, author):
            return f"Only the author of {subject} can answer its findings." + (
                "" if author else f" If it is yours, send me: register {project.repo.split('/')[1]}#{pr}"
            )
        if not later and self.store.paused(review["id"]):
            return f"{subject} had too many rounds without passing, so it waits for {self.config.owner}."
        try:
            left = self.store.answer(review["id"], int(finding[3:]), later, agent, reason[:4000])
        except Refused as error:
            return str(error)
        done = f"{finding} of {subject} is " + (
            "left for later. It moves to the project's full review when the PR merges."
            if later
            else "answered."
        )
        if left:
            return f"{done} These still need a fix or an answer: {', '.join(left)}."
        judged = self.store.current_round(review["id"])["state"] == "reviewing"
        return f"{done} " + (
            "The reviewer now judges your explanation." if judged else "Nothing holds the PR any more."
        )
