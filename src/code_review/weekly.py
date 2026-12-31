"""What is due every week: the accepted risks, the look for forgotten work, and a full review of every project."""

import contextlib
import json
import logging
import time
from collections.abc import Callable

from . import hygiene
from .account_watch import AccountWatch
from .checkouts import Checkouts
from .config import Config, Project
from .github import GitHub
from .outbox import Outbox
from .report import people, risks
from .store import Store

log = logging.getLogger("code_review")

AGAIN_AFTER = 600  # seconds, for what failed


def last_week(config: Config) -> float:
    """What was accepted after this is new in a weekly report."""
    now = time.time()
    return (hygiene.last_due(config.weekly, now) if config.weekly else now) - 7 * hygiene.DAY


class Weekly:
    """`start_full` begins the full review of a repository."""

    def __init__(
        self,
        config: Config,
        store: Store,
        outbox: Outbox,
        github: GitHub,
        trees: Checkouts,
        account_watch: AccountWatch,
        start_full: Callable,
    ):
        self.config, self.store, self.outbox, self.github, self.trees = config, store, outbox, github, trees
        self.account_watch, self.start_full = account_watch, start_full
        self.wanted = False  # somebody asked for a check now
        self._again = 0.0
        if config.weekly:
            hygiene.last_due(config.weekly, time.time())  # refuses to start with a schedule it can't read

    def run(self) -> None:
        """Do what is due. A run that was missed is made up for within a day."""
        now, due = time.time(), None
        if self.config.weekly:
            due = hygiene.last_due(self.config.weekly, now)
        if self.wanted:
            self.wanted = False
            self.checkup(f"asked {int(now)}")
        if due is None or now - due > hygiene.DAY or now < self._again:
            return
        name = time.strftime("%Y-%m-%d", time.localtime(due))
        checked, started = self.store.checked(name), self.store.started_full(name)
        unchecked = [p for p in self.config.projects if p.repo not in checked]
        unstarted = [p for p in self.config.projects if p.full_weekly and p.repo not in started]
        if not unchecked and not unstarted:
            return
        self._again = now + AGAIN_AFTER
        self._tell_risks(name)
        if unchecked:
            self.checkup(name, self.config.weekly_channel)
        for project in unstarted:
            try:
                self._full(project)
                self.store.mark_started_full(project.repo, name)
            except Exception:
                log.exception("%s: the weekly full review did not start", project.repo)

    def checkup(self, due: str, channel: str = "") -> None:
        """Look for forgotten work in the account and every project. `due` names this run."""
        try:
            self.account_watch.report(due, channel)
        except Exception:
            log.exception("the weekly check of the GitHub account failed")
        kept = {p.repo: self.store.retained(p.repo) for p in self.config.projects}
        hosts, missing = hygiene.scan(self.config.hosts, kept)
        checked = self.store.checked(due)
        for project in self.config.projects:
            if project.repo in checked:
                continue
            try:
                self._check(project, due, kept[project.repo], hosts, missing, channel)
            except Exception:  # tried again in a moment, and must not keep the others waiting
                log.exception("%s: the weekly check failed", project.repo)

    def retain(self, project: Project, branch: str, agent: str) -> str:
        """Keep the branch as it is now, wherever it is. Later commits on it are kept too, another branch isn't."""
        last = self.store.last_checkup(project.repo)
        found = {i["sha"] for i in (last["items"] if last else []) if i["name"] == branch and i["sha"]}
        with contextlib.suppress(RuntimeError):
            found.add(self.trees.tip(project.repo, branch))
        if not found:
            return f"I know no branch {branch} in {project.repo}, on GitHub or in the last weekly check."
        for sha in found:
            self.store.retain(project.repo, branch, sha, agent)
        return f"The weekly check of {project.repo} leaves {branch} alone from now on."

    def _full(self, project: Project) -> None:
        """Also without new commits, since one review seldom finds everything."""
        self.trees.tip(
            project.repo, project.base
        )  # raises if the branch isn't here yet, so that it is tried again
        self.start_full(project.repo, weekly=True)

    def _tell_risks(self, due: str) -> None:
        found = {p.repo: self.store.accepted(p.repo) for p in self.config.projects}
        if text := risks(self.config.owner, found, last_week(self.config)):
            named = people([r for accepted in found.values() for r in accepted])
            # It mentions the owner itself, so it goes to no project's contact.
            payload = {"text": text, "people": named, "channel": self.config.weekly_channel}
            self.outbox.add(f"accepted risks {due}", "relay", payload)

    def _check(
        self, project: Project, due: str, kept: list, hosts: dict, missing: dict, channel: str
    ) -> None:
        repo = project.repo
        items = hygiene.candidates(
            repo,
            project.base,
            self.github.pulls(repo),
            self.trees.branches(repo, project.base, kept),
            hosts,
            lambda sha: self.trees.pushed(repo, sha),
            time.time(),
            self.config.idle_days,
            set(kept),
        )
        setting = self._keep_deleting_branches(repo)
        result = {"items": items, "missing": missing, "setting": setting}
        text, cut = hygiene.describe(repo, items, missing, setting)
        if text:
            payload = {"text": text, "agent": None, "application": project.application, "channel": channel}
            if cut:
                payload |= {"file": json.dumps(result, indent=1), "name": f"{repo.split('/')[1]}-check.json"}
            self.outbox.add(f"{repo} check {due}", "relay", payload)
        self.store.save_checkup(repo, due, result)

    def _keep_deleting_branches(self, repo: str) -> str:
        """GitHub's setting to delete the branch of a merged pull request. Says so if it was off."""
        if self.github.deletes_branches(repo):
            return ""
        why = "no host is set up for that"
        if self.config.gh_host:
            change = ("gh", "api", "-X", "PATCH", f"repos/{repo}", "-F", "delete_branch_on_merge=true")
            try:
                # Its answer has the new value. Reading the setting again right away can still give the old one.
                if json.loads(hygiene.on_host(self.config.gh_host, *change)).get("delete_branch_on_merge"):
                    return "Automatic deletion of merged branches was off on GitHub. I turned it back on."
                why = "GitHub left it off"
            except (OSError, ValueError) as error:
                why = str(error)
        return f"Automatic deletion of merged branches is off on GitHub, and I couldn't turn it on: {why}."
