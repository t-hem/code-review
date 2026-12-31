"""One pass over every project: notice pull requests, get each new commit reviewed, report, and merge."""

import logging
import time
from contextlib import contextmanager

import httpx

from .account import Account
from .account_watch import AccountWatch
from .base_watch import BaseWatch
from .checkouts import Checkouts
from .config import Config, Project
from .github import GitHub, NotMergeable
from .origin import OURS, origin
from .outbox import Outbox
from .reporter import Reporter
from .reviewers import Reviewers
from .store import Store
from .switchboard import Switchboard
from .weekly import Weekly

log = logging.getLogger("code_review")

FINISHED = ("clear", "changes_requested", "failed")


@contextmanager
def _contained(what: str):
    """Keep trouble with one project or review from stopping the others. The next pass tries again, so a host that
    doesn't answer for a moment, as Switchboard during a restart, gets a line in the log and not a traceback."""
    try:
        yield
    except (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError) as error:
        try:
            where = error.request.url.netloc.decode()
        except RuntimeError:  # httpx raises this for an error that has no request
            where = "a host"
        kind = type(error).__name__
        log.warning("%s: no answer from %s (%s), trying again on the next pass", what, where, kind)
    except Exception:
        log.exception("%s: this pass failed", what)


class Service:
    def __init__(
        self,
        config: Config,
        store: Store,
        github: GitHub,
        board: Switchboard,
        trees: Checkouts,
        person: Account | None = None,
    ):
        self.config, self.store, self.github, self.trees = config, store, github, trees
        self.outbox = Outbox(store)
        self.base_watch = BaseWatch(config, store, self.outbox, github, trees)
        self.reporter = Reporter(config, store, self.outbox, github)
        self.reviewers = Reviewers(config, store, board, trees, self.reporter)
        self.account_watch = AccountWatch(config, store, self.outbox, person)
        self.weekly = Weekly(config, store, self.outbox, github, trees, self.account_watch, self.start_full)

    def tick(self) -> None:
        for project in self.config.projects:
            with _contained(project.repo):
                self._project(project)

    def _project(self, project: Project) -> None:
        pulls = {p["number"]: p for p in self.github.pulls(project.repo) if p["base"]["ref"] == project.base}
        for review in self.store.open_reviews(project.repo):
            if review["pr"] is not None and review["pr"] not in pulls:
                with _contained(f"{project.repo} #{review['pr']}"):
                    self._closed(project, review)
        self.trees.fetch(project.repo)
        for pull in pulls.values():
            with _contained(f"{project.repo} #{pull['number']}"):
                self._pull(project, pull)
        for review in self.store.open_reviews(project.repo):
            if review["pr"] is None:
                with _contained(f"{project.repo} {review['branch']}"):
                    self._full(project, review)
        self.reporter.cancel_checks(project)
        self.base_watch.look(project)

    def _pull(self, project: Project, pull: dict) -> None:
        repo, number, head = project.repo, pull["number"], pull["head"]["sha"]
        review = self.store.review_of(repo, number)
        if review is None:
            # What the App opened, it opened for an agent (see `commands`).
            kind = origin(pull, self.config.trusted | {self.github.login()})
            self.store.create_review(repo, number, kind)
            review = self.store.review_of(repo, number)
        elif review["state"] != "open":
            self.store.set_state(review["id"], "open")
        if pull.get("draft"):
            return
        if review["origin"] != OURS:
            self.reporter.external(project, review)
            if not self.config.external or not self.trees.fetch_pull(repo, number, head):
                return
        current = self.store.current_round(review["id"])
        if current and current["state"] in FINISHED and not current["reported"]:
            self.reporter.round(project, review, current)  # first, since a new push may already be here
        if current and current["sha"] != head and self.store.paused(review["id"]):
            return
        new = current is None or current["sha"] != head
        if new and review["origin"] != OURS and self._enough_external():
            return  # the next day's passes take it up
        self.store.start_round(review["id"], head, self.trees.tip(repo, project.base))
        round_ = self.store.current_round(review["id"])
        if round_["check_id"] is None:
            self.store.set_check(round_["id"], self.github.start_check(repo, head))
        if round_["state"] == "reviewing":
            self.reviewers.work_on(project, review, round_)
            round_ = self.store.current_round(review["id"])
        if round_["state"] in FINISHED and not round_["reported"]:
            self.reporter.round(project, review, round_)
        if project.merge and self.store.may_merge(review["id"], head):
            self._merge(project, review, round_)

    def start_full(self, repo: str, branch: str = "", focus: str = "", weekly: bool = False) -> int | str:
        """Begin a full review. Returns its number, or why there is none."""
        project = next((p for p in self.config.projects if p.repo == repo), None)
        if project is None:
            return "Code Review doesn't know this project."
        branch = branch.strip() or project.base
        try:
            sha = self.trees.tip(repo, branch)
        except RuntimeError:
            return f"I know no branch {branch} in {repo}. If it is new, try again in a minute."
        return (
            self.store.start_full(repo, branch, sha, focus.strip()[:4000], weekly)
            or "This review is already running."
        )

    def _full(self, project: Project, review) -> None:
        round_ = self.store.current_round(review["id"])
        if round_["state"] == "reviewing":
            self.reviewers.work_on(project, review, round_)
            round_ = self.store.current_round(review["id"])
        if round_["state"] not in FINISHED:
            return
        self.reporter.full(project, review, round_)
        self._finish(review, "done")

    def _enough_external(self) -> bool:
        return self.store.external_rounds(time.time() - 24 * 3600) >= self.config.external_per_day

    def _merge(self, project: Project, review, round_) -> None:
        repo, pr, sha = project.repo, review["pr"], round_["sha"]
        pull = self.github.pull(repo, pr)
        if pull["head"]["sha"] != sha or pull["mergeable"] is None:
            return  # moved on, or GitHub is still working it out
        if not pull["mergeable"]:
            text = f"{repo} #{pr} is clear but conflicts with {project.base}. Update the branch and push; it is then reviewed again."
            self.reporter.tell(project, review, f"conflict {sha[:12]}", text)
            return
        if not self.github.others_pass(repo, sha):
            return
        self.trees.fetch(repo)  # another merge in this same pass may have changed the base
        base = self.trees.tip(repo, project.base)
        if self.trees.overlap(repo, sha, round_["base"], base):
            log.info("%s #%s: %s changed the same files, so it is reviewed again", repo, pr, project.base)
            self.store.start_round(review["id"], sha, base, again=True)
            return
        try:
            merged = self.github.merge(repo, pr, sha)
        except NotMergeable as error:
            self.reporter.tell(
                project,
                review,
                f"refused {sha[:12]}",
                f"{repo} #{pr} is clear, but GitHub refused to merge it: {error}",
            )
            return
        self._merged(project, review, merged)

    def _merged(self, project: Project, review, merged: str) -> None:
        self.store.add_merge(project.repo, merged, review["id"])
        carried = self.store.carry_over(review["id"], project.repo, project.base)
        self.reporter.merged(project, review, merged, carried)
        self._finish(review, "merged")

    def _closed(self, project: Project, review) -> None:
        pull = self.github.pull(project.repo, review["pr"])
        if pull["state"] == "open":
            return  # retargeted to another branch, or the list was a moment behind
        by_us = (pull.get("merged_by") or {}).get("login") == self.github.login()
        if pull.get("merged") and by_us:
            self._merged(project, review, pull["merge_commit_sha"])  # we stopped before recording it
        else:
            self._finish(review, "closed")

    def _finish(self, review, state: str) -> None:
        """Close the review, even if its reviewer can't be stopped now. Its files stay until it is."""
        stopped = self.reviewers.release(review["id"])
        self.store.set_state(review["id"], state)
        if stopped:
            self.trees.remove(review["id"])
