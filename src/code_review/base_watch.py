"""Watches the base branches for what got there without a review. GitHub can't prevent that on the free plan."""

import logging

from .checkouts import Checkouts
from .config import Config, Project
from .github import GitHub
from .outbox import Outbox
from .report import incident
from .store import Store

log = logging.getLogger("code_review")


class BaseWatch:
    def __init__(self, config: Config, store: Store, outbox: Outbox, github: GitHub, trees: Checkouts):
        self.config, self.store, self.outbox, self.github, self.trees = config, store, outbox, github, trees

    def look(self, project: Project) -> None:
        """Compare the branch with where it was last time. It starts from where the branch is when first seen."""
        repo = project.repo
        tip, seen = self.trees.tip(repo, project.base), self.store.watched(repo)
        if seen and seen != tip:
            steps = self.trees.steps(repo, seen, tip)
            ours = self.store.merges(repo)
            strange = [
                step
                for step in steps or []
                if step["sha"] not in ours and not self.github.merged_by_us(repo, step["sha"])
            ]
            if steps is None or strange:
                self._report(project, seen, tip, strange, rewritten=steps is None)
        self.store.watch(repo, tip)

    def _report(self, project: Project, old: str, new: str, commits: list[dict], rewritten: bool) -> None:
        repo, base = project.repo, project.base
        number = self.store.add_incident(repo, old, new, rewritten, commits)
        log.warning("incident %s: %s %s changed without review", number, repo, base)
        text = incident(number, repo, base, old, new, commits, rewritten, self.config.owner)
        self.outbox.add(f"incident {number}", "relay", {"text": text, "application": project.application})
