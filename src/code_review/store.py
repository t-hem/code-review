"""Reviews, their rounds and findings."""

import json
import sqlite3
import threading
import time

from .origin import OURS

SEVERITIES = ("critical", "high", "medium", "low")
BLOCKING = ("critical", "high")
HOLDING = (*BLOCKING, "medium")  # in our own pull requests, where a medium one waits for an answer
PAUSE_AT = 6  # unsuccessful rounds, after which our own pull request waits for the owner
DISPOSITIONS = ("resolved", "still_open", "withdrawn")

FIRST = """
CREATE TABLE IF NOT EXISTS reviews(
  id INTEGER PRIMARY KEY, repo TEXT NOT NULL, pr INTEGER, origin TEXT NOT NULL CHECK(origin IN ('ours','external')),
  state TEXT NOT NULL DEFAULT 'open', created REAL NOT NULL,
  resumed INTEGER NOT NULL DEFAULT 0, branch TEXT, UNIQUE(repo, pr));
CREATE UNIQUE INDEX IF NOT EXISTS one_full_review ON reviews(repo, branch) WHERE pr IS NULL;
CREATE TRIGGER IF NOT EXISTS origin_is_fixed BEFORE UPDATE OF origin ON reviews
  WHEN NEW.origin <> OLD.origin BEGIN SELECT RAISE(ABORT, 'the origin of a review cannot change'); END;
CREATE TABLE IF NOT EXISTS rounds(
  id INTEGER PRIMARY KEY, review INTEGER NOT NULL REFERENCES reviews(id), number INTEGER NOT NULL, sha TEXT NOT NULL,
  base TEXT, state TEXT NOT NULL DEFAULT 'reviewing', summary TEXT, submission TEXT, created REAL NOT NULL,
  asked REAL, attempts INTEGER NOT NULL DEFAULT 0, check_id INTEGER, reported INTEGER NOT NULL DEFAULT 0,
  reminded REAL, focus TEXT, UNIQUE(review, number));
CREATE TABLE IF NOT EXISTS sessions(
  id INTEGER PRIMARY KEY, review INTEGER NOT NULL REFERENCES reviews(id), token TEXT NOT NULL UNIQUE,
  task TEXT, session TEXT, state TEXT NOT NULL DEFAULT 'launching', used REAL NOT NULL);
CREATE TABLE IF NOT EXISTS authors(
  repo TEXT NOT NULL, pr INTEGER NOT NULL, agent TEXT NOT NULL, PRIMARY KEY(repo, pr));
CREATE TABLE IF NOT EXISTS watched(repo TEXT PRIMARY KEY, sha TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS incidents(
  id INTEGER PRIMARY KEY, repo TEXT NOT NULL, old TEXT NOT NULL, new TEXT NOT NULL, rewritten INTEGER NOT NULL,
  commits TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'open', at REAL NOT NULL, closed REAL, UNIQUE(repo, old, new));
CREATE TABLE IF NOT EXISTS checkups(
  id INTEGER PRIMARY KEY, repo TEXT NOT NULL, due TEXT NOT NULL, at REAL NOT NULL, result TEXT NOT NULL,
  UNIQUE(repo, due));
CREATE TABLE IF NOT EXISTS weekly_full(repo TEXT NOT NULL, due TEXT NOT NULL, PRIMARY KEY(repo, due));
CREATE TABLE IF NOT EXISTS retained(
  id INTEGER PRIMARY KEY, repo TEXT NOT NULL, branch TEXT NOT NULL, sha TEXT NOT NULL, agent TEXT NOT NULL,
  at REAL NOT NULL, UNIQUE(repo, branch, sha));
CREATE TABLE IF NOT EXISTS noticed(
  kind TEXT NOT NULL, name TEXT NOT NULL, value TEXT NOT NULL, since REAL NOT NULL, PRIMARY KEY(kind, name));
CREATE TABLE IF NOT EXISTS kept_codespaces(name TEXT PRIMARY KEY, until REAL NOT NULL, agent TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS answered(message INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS merges(
  repo TEXT NOT NULL, sha TEXT NOT NULL, review INTEGER NOT NULL REFERENCES reviews(id), at REAL NOT NULL,
  PRIMARY KEY(repo, sha));
CREATE TABLE IF NOT EXISTS findings(
  id INTEGER PRIMARY KEY, review INTEGER NOT NULL REFERENCES reviews(id), number INTEGER NOT NULL,
  first_round INTEGER NOT NULL REFERENCES rounds(id), severity TEXT NOT NULL, title TEXT NOT NULL,
  location TEXT NOT NULL, evidence TEXT NOT NULL, impact TEXT NOT NULL, fix TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'open', UNIQUE(review, number));
CREATE TABLE IF NOT EXISTS finding_events(
  finding INTEGER NOT NULL REFERENCES findings(id), round INTEGER NOT NULL REFERENCES rounds(id),
  disposition TEXT NOT NULL, note TEXT NOT NULL, UNIQUE(finding, round));
CREATE TABLE IF NOT EXISTS outbox(
  key TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'waiting',
  attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0, ref TEXT, error TEXT);
"""

SECOND = """
CREATE TABLE risks(
  finding INTEGER PRIMARY KEY REFERENCES findings(id), agent TEXT NOT NULL, reason TEXT NOT NULL, at REAL NOT NULL);
ALTER TABLE rounds ADD COLUMN weekly INTEGER NOT NULL DEFAULT 0;
"""

# An answer belongs to the round whose result it answers. If the finding is still open after the next, it needs a new one.
THIRD = """
ALTER TABLE findings ADD COLUMN kind TEXT NOT NULL DEFAULT 'defect';
CREATE TABLE answers(
  finding INTEGER NOT NULL REFERENCES findings(id), round INTEGER NOT NULL REFERENCES rounds(id),
  later INTEGER NOT NULL, agent TEXT NOT NULL, reason TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(finding, round));
"""

# Each step takes the database from one version to the next, and SQLite's `user_version` counts those done. Only add to the
# end. The first says IF NOT EXISTS, since databases from before the numbering have all of it and version 0.
STEPS = [FIRST, SECOND, THIRD]


def migrate(db: sqlite3.Connection, steps: list[str]) -> None:
    """Bring the database up to date. Each step happens completely or not at all."""
    while True:
        with _Transaction(db):
            done = db.execute("PRAGMA user_version").fetchone()[0]
            if done > len(steps):
                raise RuntimeError(
                    f"the database has version {done}, and this program knows only {len(steps)}"
                )
            if done == len(steps):
                return
            for statement in _statements(steps[done]):
                db.execute(statement)
            db.execute(f"PRAGMA user_version={done + 1}")


def _statements(script: str) -> list[str]:
    """One by one, since `executescript` would end the transaction. A trigger has semicolons of its own."""
    out, part = [], ""
    for line in script.splitlines(keepends=True):
        part += line
        if sqlite3.complete_statement(part):
            out.append(part)
            part = ""
    return out + ([part] if part.strip() else [])


class Refused(Exception):
    """The request can't be accepted. The text says why, for the reviewer."""


class Store:
    def __init__(self, path: str):
        self.path, self._local = path, threading.local()
        self.db.execute("PRAGMA journal_mode=WAL")
        migrate(self.db, STEPS)

    @property
    def db(self) -> sqlite3.Connection:
        """This thread's own connection, so that no thread writes inside another's transaction."""
        if not hasattr(self._local, "db"):
            db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            self._local.db = db
        return self._local.db

    def create_review(self, repo: str, pr: int | None, origin: str) -> int:
        return self.db.execute(
            "INSERT INTO reviews(repo,pr,origin,created) VALUES(?,?,?,?)", (repo, pr, origin, time.time())
        ).lastrowid

    def review(self, review: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM reviews WHERE id=?", (review,)).fetchone()

    def review_by_token(self, token: str) -> int | None:
        """The review that the reviewer with this token may touch."""
        row = self.db.execute(
            "SELECT review FROM sessions WHERE token=? AND state<>'ended'", (token,)
        ).fetchone()
        return row["review"] if row else None

    def open_reviews(self, repo: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM reviews WHERE repo=? AND state='open'", (repo,)).fetchall()

    def set_state(self, review: int, state: str) -> None:
        self.db.execute("UPDATE reviews SET state=? WHERE id=?", (state, review))

    def review_of(self, repo: str, pr: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM reviews WHERE repo=? AND pr=?", (repo, pr)).fetchone()

    def full_review_of(self, repo: str, branch: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM reviews WHERE repo=? AND branch=? AND pr IS NULL", (repo, branch)
        ).fetchone()

    def author(self, repo: str, pr: int | None) -> str | None:
        """The agent that hears about a pull request."""
        row = self.db.execute("SELECT agent FROM authors WHERE repo=? AND pr=?", (repo, pr)).fetchone()
        return row["agent"] if row else None

    def set_author(self, repo: str, pr: int, agent: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO authors VALUES(?,?,?)", (repo, pr, agent))

    def watched(self, repo: str) -> str | None:
        """Where the base branch was when we last looked."""
        row = self.db.execute("SELECT sha FROM watched WHERE repo=?", (repo,)).fetchone()
        return row["sha"] if row else None

    def watch(self, repo: str, sha: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO watched VALUES(?,?)", (repo, sha))

    def add_merge(self, repo: str, sha: str, review: int) -> None:
        self.db.execute("INSERT OR IGNORE INTO merges VALUES(?,?,?,?)", (repo, sha, review, time.time()))

    def merges(self, repo: str) -> set[str]:
        """The commits that we put on the base branch."""
        return {r["sha"] for r in self.db.execute("SELECT sha FROM merges WHERE repo=?", (repo,))}

    def add_incident(self, repo: str, old: str, new: str, rewritten: bool, commits: list[dict]) -> int:
        """Record a change that skipped review and return its number. The same change again keeps the first one."""
        self.db.execute(
            "INSERT OR IGNORE INTO incidents(repo,old,new,rewritten,commits,at) VALUES(?,?,?,?,?,?)",
            (repo, old, new, rewritten, json.dumps(commits), time.time()),
        )
        return self.db.execute(
            "SELECT id FROM incidents WHERE repo=? AND old=? AND new=?", (repo, old, new)
        ).fetchone()["id"]

    def accept_incident(self, incident: int) -> bool:
        """Close it, since the owner is fine with the change. False if it isn't open."""
        done = self.db.execute(
            "UPDATE incidents SET state='accepted', closed=? WHERE id=? AND state='open'",
            (time.time(), incident),
        )
        return bool(done.rowcount)

    def start_round(self, review: int, sha: str, base: str | None = None, again: bool = False) -> int:
        """Begin reviewing a commit and return the round's number. The commit under review again changes nothing,
        unless `again` asks for a new look at it. An older commit that came back gets a new round."""
        with self._transaction():
            current = self.current_round(review)
            if current and current["sha"] == sha and not again:
                return current["number"]
            self.db.execute(
                "UPDATE rounds SET state='superseded' WHERE review=? AND state='reviewing'", (review,)
            )
            number = self._next("rounds", review)
            self.db.execute(
                "INSERT INTO rounds(review,number,sha,base,created) VALUES(?,?,?,?,?)",
                (review, number, sha, base, time.time()),
            )
            return number

    def start_full(
        self, repo: str, branch: str, sha: str, focus: str = "", weekly: bool = False
    ) -> int | None:
        """Begin a full review of a branch and return the review, or None if one is under way. A branch has one
        lasting full review, so that each run has to say what became of the findings still open."""
        with self._transaction():
            row = self.full_review_of(repo, branch)
            if row and row["state"] == "open":
                return None
            if row:
                review = row["id"]
                self.db.execute("UPDATE reviews SET state='open' WHERE id=?", (review,))
            else:
                review = self.db.execute(
                    "INSERT INTO reviews(repo,branch,origin,created) VALUES(?,?,?,?)",
                    (repo, branch, OURS, time.time()),
                ).lastrowid
            self.db.execute(
                "INSERT INTO rounds(review,number,sha,focus,weekly,created) VALUES(?,?,?,?,?,?)",
                (review, self._next("rounds", review), sha, focus or None, weekly, time.time()),
            )
            return review

    def retry_failed(self, review: int) -> bool:
        """Begin a new round on the same commit, if the current one failed. Checked and done in one step, because a
        push may start another round at the same moment."""
        with self._transaction():
            current = self.current_round(review)
            if not current or current["state"] != "failed":
                return False
            self.db.execute(
                "INSERT INTO rounds(review,number,sha,base,focus,weekly,created)"
                " SELECT review,?,sha,base,focus,weekly,? FROM rounds WHERE id=?",
                (self._next("rounds", review), time.time(), current["id"]),
            )
            return True

    def unsuccessful(self, review: int) -> int:
        """How many rounds asked for changes, since the start or since the owner let it continue."""
        return self.db.execute(
            "SELECT count(*) FROM rounds o JOIN reviews r ON r.id=o.review"
            " WHERE r.id=? AND o.state='changes_requested' AND o.number>r.resumed",
            (review,),
        ).fetchone()[0]

    def paused(self, review: int) -> bool:
        """Only for our own pull requests. Someone else's are held back by the daily limit."""
        row = self.review(review)
        ours = row and row["origin"] == OURS and row["pr"] is not None
        return bool(ours) and self.unsuccessful(review) >= PAUSE_AT

    def resume(self, review: int) -> None:
        self.db.execute(
            "UPDATE reviews SET resumed=(SELECT coalesce(max(number),0) FROM rounds WHERE review=reviews.id) WHERE id=?",
            (review,),
        )

    def open_findings(self, review: int) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM findings WHERE review=? AND state='open' ORDER BY number", (review,)
        )
        return [self._told(r) for r in rows]

    def _told(self, row) -> dict:
        """A finding with what its author answered and why the reviewer kept it, the newest last."""
        answers = self.db.execute("SELECT reason FROM answers WHERE finding=? ORDER BY at", (row["id"],))
        notes = self.db.execute(
            "SELECT note FROM finding_events WHERE finding=? AND disposition='still_open' ORDER BY round",
            (row["id"],),
        )
        return {
            "id": label(row["number"]),
            **{k: row[k] for k in FIELDS},
            "answers": [r["reason"] for r in answers],
            "kept_because": [r["note"] for r in notes],
        }

    def unanswered(self, review: int) -> list[str]:
        """The findings that hold the merge and have no answer since the last result."""
        severities = self._holding(review)
        rows = self.db.execute(
            "SELECT number FROM findings WHERE review=? AND state='open'"
            f" AND severity IN ({','.join('?' * len(severities))}) AND id NOT IN"
            " (SELECT finding FROM answers WHERE round=(SELECT max(id) FROM rounds WHERE review=?)) ORDER BY number",
            (review, *severities, review),
        )
        return [label(r["number"]) for r in rows]

    def _holding(self, review: int) -> tuple[str, ...]:
        """A stranger can't answer us, and a review of a whole repository holds nothing."""
        row = self.review(review)
        return HOLDING if row["origin"] == OURS and row["pr"] is not None else BLOCKING

    def answer(self, review: int, number: int, later: bool, agent: str, reason: str) -> list[str]:
        """The author's answer to a finding that holds the merge: why the code is right, or that it is `later` work.
        Returns the findings that still need one. After the last, the reviewer judges the explanations in a new round on
        the same commit. If there are none to judge, the pull request is clear."""
        with self._transaction():
            current = self.current_round(review)
            if not current or current["state"] != "changes_requested":
                raise Refused("No result is waiting for an answer. If a review is running, wait for it.")
            found = self.db.execute(
                "SELECT * FROM findings WHERE review=? AND number=? AND state='open'", (review, number)
            ).fetchone()
            if not found:
                raise Refused(f"There is no open finding {label(number)}.")
            if found["severity"] not in HOLDING:
                raise Refused(f"{label(number)} is {found['severity']}, so it needs no answer.")
            if later and found["severity"] in BLOCKING:
                raise Refused(f"{label(number)} is {found['severity']}, so it can't wait. Fix or explain it.")
            self.db.execute(
                "INSERT OR REPLACE INTO answers VALUES(?,?,?,?,?,?)",
                (found["id"], current["id"], later, agent, reason, time.time()),
            )
            if later:
                self.db.execute("UPDATE findings SET state='later' WHERE id=?", (found["id"],))
            if left := self.unanswered(review):
                return left
            explained = self.db.execute(
                "SELECT 1 FROM answers a JOIN findings f ON f.id=a.finding WHERE a.round=? AND f.state='open'",
                (current["id"],),
            ).fetchone()
            state, summary = (
                ("reviewing", None) if explained else ("clear", "What held the merge is left for later.")
            )
            self.db.execute(
                "INSERT INTO rounds(review,number,sha,base,state,summary,created) VALUES(?,?,?,?,?,?,?)",
                (
                    review,
                    self._next("rounds", review),
                    current["sha"],
                    current["base"],
                    state,
                    summary,
                    time.time(),
                ),
            )
            return []

    def left_for_later(self, review: int) -> list[dict]:
        rows = self.db.execute(
            "SELECT f.*, a.reason FROM findings f JOIN answers a ON a.finding=f.id AND a.later=1"
            " WHERE f.review=? AND f.state='later' GROUP BY f.id ORDER BY f.number",
            (review,),
        )
        return [{**r, "finding": r["id"], "id": label(r["number"])} for r in map(dict, rows)]

    def carry_over(self, review: int, repo: str, base: str) -> list[str]:
        """Move what was left for later to the lasting full review of the base branch, so that it isn't lost with the pull
        request. Returns the new names. Doing it again moves nothing twice."""
        with self._transaction():
            left = self.left_for_later(review)
            if not left:
                return []
            row = self.full_review_of(repo, base)
            whole = (
                row["id"]
                if row
                else self.db.execute(
                    "INSERT INTO reviews(repo,branch,origin,state,created) VALUES(?,?,?,'done',?)",
                    (repo, base, OURS, time.time()),
                ).lastrowid
            )
            pr = self.review(review)["pr"]
            names = []
            for item in left:
                number = self._next("findings", whole)
                item["evidence"] += f"\n\nLeft for later in #{pr}: {item['reason']}"
                self._add_finding(whole, number, item["first_round"], item)
                self.db.execute("UPDATE findings SET state='carried_over' WHERE id=?", (item["finding"],))
                names.append(label(number))
            return names

    def _add_finding(self, review: int, number: int, round_id: int, item: dict) -> None:
        self.db.execute(
            f"INSERT INTO findings(review,number,first_round,{','.join(FIELDS)}) VALUES(?,?,?{',?' * len(FIELDS)})",
            (review, number, round_id, *(item[k] for k in FIELDS)),
        )

    def accept_risk(self, review: int, number: int, agent: str, reason: str) -> bool:
        """Leave an open finding alone on purpose. False if there is no such open finding."""
        with self._transaction():
            found = self.db.execute(
                "SELECT id FROM findings WHERE review=? AND number=? AND state='open'", (review, number)
            ).fetchone()
            if found is None:
                return False
            self.db.execute("UPDATE findings SET state='accepted' WHERE id=?", (found["id"],))
            self.db.execute(
                "INSERT OR REPLACE INTO risks VALUES(?,?,?,?)", (found["id"], agent, reason, time.time())
            )
            return True

    def reopen_risk(self, finding: int) -> bool:
        done = self.db.execute("UPDATE findings SET state='open' WHERE id=? AND state='accepted'", (finding,))
        return bool(done.rowcount)

    def accepted(self, repo: str) -> list[dict]:
        """The accepted risks of a repository. They all come from its full reviews."""
        rows = self.db.execute(
            "SELECT f.*, k.agent, k.reason, k.at FROM findings f JOIN risks k ON k.finding=f.id"
            " JOIN reviews r ON r.id=f.review WHERE r.repo=? AND f.state='accepted' ORDER BY f.review, f.number",
            (repo,),
        )
        return [{**r, "finding": r["id"], "id": label(r["number"])} for r in map(dict, rows)]

    def current_round(self, review: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM rounds WHERE review=? ORDER BY number DESC LIMIT 1", (review,)
        ).fetchone()

    def set_check(self, round_id: int, check: int | None) -> None:
        """The check on GitHub that shows this round's result."""
        self.db.execute("UPDATE rounds SET check_id=? WHERE id=?", (check, round_id))

    def stray_checks(self, repo: str) -> list[sqlite3.Row]:
        """The rounds with a check that no result will end, since the commit was replaced or the pull request closed."""
        return self.db.execute(
            "SELECT o.id, o.check_id FROM rounds o JOIN reviews r ON r.id=o.review WHERE r.repo=?"
            " AND o.check_id IS NOT NULL AND o.reported=0 AND (o.state='superseded' OR r.state<>'open')",
            (repo,),
        ).fetchall()

    def mark_reported(self, round_id: int) -> None:
        self.db.execute("UPDATE rounds SET reported=1 WHERE id=?", (round_id,))

    def submit(
        self, review: int, number: int, sha: str, summary: str, findings: list[dict], prior: list[dict]
    ) -> dict:
        """Save one round's result. Repeating the same submission returns the same answer. It names the round, since
        the same commit gets another one when its base changed, and a late repeat must not answer that."""
        submission = json.dumps([summary, findings, prior], sort_keys=True)
        with self._transaction():
            row = self.db.execute(
                "SELECT * FROM rounds WHERE review=? AND number=?", (review, number)
            ).fetchone()
            if row is None:
                raise Refused(f"There is no round {number}. Call get_review_context for the current one.")
            if row["sha"] != sha:
                raise Refused(
                    f"round {number} is about {row['sha']}, not {sha}. Call get_review_context for the current one."
                )
            if row["submission"] is not None:
                if row["submission"] != submission:
                    raise Refused("A different result is already saved for this round.")
                return self._answer(review, row["id"])
            if row["state"] != "reviewing":
                raise Refused(
                    "This round was replaced or has ended. Call get_review_context for the current one."
                )
            self._check(review, findings, prior)
            for item in prior:
                finding = self.db.execute(
                    "SELECT id FROM findings WHERE review=? AND number=?", (review, int(item["id"][3:]))
                ).fetchone()["id"]
                self.db.execute(
                    "INSERT INTO finding_events VALUES(?,?,?,?)",
                    (finding, row["id"], item["disposition"], item["note"]),
                )
                if item["disposition"] != "still_open":
                    self.db.execute("UPDATE findings SET state=? WHERE id=?", (item["disposition"], finding))
            for item in findings:
                self._add_finding(
                    review, self._next("findings", review), row["id"], {"kind": "defect", **item}
                )
            state = "changes_requested" if self.unanswered(review) else "clear"
            self.db.execute(
                "UPDATE rounds SET state=?,summary=?,submission=? WHERE id=?",
                (state, summary, submission, row["id"]),
            )
            return self._answer(review, row["id"])

    def may_merge(self, review: int, head: str) -> bool:
        """Only our own PR, and only if its current head is the newest commit reviewed and came out clear."""
        row = self.review(review)
        current = self.current_round(review)
        return bool(
            row
            and row["origin"] == OURS
            and row["pr"] is not None
            and row["state"] == "open"
            and current
            and current["sha"] == head
            and current["state"] == "clear"
        )

    def fail_round(self, round_id: int) -> None:
        """No reviewer finished it. A result that came in at the last moment stands."""
        self.db.execute("UPDATE rounds SET state='failed' WHERE id=? AND state='reviewing'", (round_id,))

    def mark_asked(self, round_id: int, session: int) -> None:
        """This reviewer has been given this round now."""
        with self._transaction():
            now = time.time()
            self.db.execute("UPDATE rounds SET asked=? WHERE id=?", (now, round_id))
            self.db.execute("UPDATE sessions SET used=? WHERE id=?", (now, session))

    def mark_reminded(self, round_id: int) -> None:
        self.db.execute("UPDATE rounds SET reminded=asked WHERE id=?", (round_id,))

    def was_answered(self, review: int, number: int) -> bool:
        """Whether the author answered findings after this round."""
        return bool(
            self.db.execute(
                "SELECT 1 FROM answers a JOIN rounds o ON o.id=a.round WHERE o.review=? AND o.number=?",
                (review, number),
            ).fetchone()
        )

    def external_rounds(self, since: float) -> int:
        """How many rounds of other people's pull requests began after this."""
        return self.db.execute(
            "SELECT count(*) FROM rounds o JOIN reviews r ON r.id=o.review WHERE r.origin<>? AND o.created>?",
            (OURS, since),
        ).fetchone()[0]

    def add_session(self, review: int, token: str) -> int:
        return self.db.execute(
            "INSERT INTO sessions(review,token,used) VALUES(?,?,?)", (review, token, time.time())
        ).lastrowid

    def new_session(self, review: int, round_id: int, token: str) -> sqlite3.Row:
        """A reviewer about to start, which counts as one more attempt at this round."""
        with self._transaction():
            made = self.add_session(review, token)
            self.db.execute("UPDATE rounds SET attempts=attempts+1, asked=NULL WHERE id=?", (round_id,))
        return self.db.execute("SELECT * FROM sessions WHERE id=?", (made,)).fetchone()

    def session_started(self, session: int, task: str, execution: str | None) -> None:
        """Switchboard has it. `execution` is the harness's own session, which can become known later."""
        self.db.execute(
            "UPDATE sessions SET task=?, session=?, state='active' WHERE id=?", (task, execution, session)
        )

    def open_session(self, review: int) -> sqlite3.Row | None:
        """The reviewer this review has now."""
        return self.db.execute(
            "SELECT * FROM sessions WHERE review=? AND state<>'ended' ORDER BY id DESC LIMIT 1", (review,)
        ).fetchone()

    def open_sessions(self) -> list[sqlite3.Row]:
        """Every reviewer, and whether it is `busy` with a round. Those of other people's code come first, and then the
        one that was asked longest ago."""
        return self.db.execute(
            "SELECT s.*, r.origin, EXISTS(SELECT 1 FROM rounds o WHERE o.review=r.id AND o.state='reviewing') AS busy"
            " FROM sessions s JOIN reviews r ON r.id=s.review WHERE s.state<>'ended' ORDER BY r.origin=?, s.used",
            (OURS,),
        ).fetchall()

    def idle_sessions(self, before: float) -> list[sqlite3.Row]:
        """The reviewers last asked before this time, and those whose review is `over`."""
        return self.db.execute(
            "SELECT s.*, r.state<>'open' AS over FROM sessions s JOIN reviews r ON r.id=s.review"
            " WHERE s.state='active' AND (s.used<? OR r.state<>'open')",
            (before,),
        ).fetchall()

    def end_session(self, session: int) -> None:
        self.db.execute("UPDATE sessions SET state='ended' WHERE id=?", (session,))

    def message_answered(self, message: int) -> bool:
        """Whether this message in Relay has had its answer."""
        return bool(self.db.execute("SELECT 1 FROM answered WHERE message=?", (message,)).fetchone())

    def mark_message_answered(self, message: int) -> None:
        self.db.execute("INSERT OR IGNORE INTO answered VALUES(?)", (message,))

    def notice(self, kind: str, name: str, value: str, now: float) -> float:
        """Remember what is so, and return since when. What is remembered already keeps its value until `forget`."""
        self.db.execute("INSERT OR IGNORE INTO noticed VALUES(?,?,?,?)", (kind, name, value, now))
        row = self.db.execute("SELECT since FROM noticed WHERE kind=? AND name=?", (kind, name)).fetchone()
        return row["since"]

    def noticed(self, kind: str) -> dict[str, str]:
        rows = self.db.execute("SELECT name, value FROM noticed WHERE kind=?", (kind,))
        return {r["name"]: r["value"] for r in rows}

    def forget(self, kind: str, name: str) -> None:
        self.db.execute("DELETE FROM noticed WHERE kind=? AND name=?", (kind, name))

    def keep_codespace(self, name: str, until: float, agent: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO kept_codespaces VALUES(?,?,?)", (name, until, agent))

    def kept_codespaces(self, now: float) -> set[str]:
        return {r["name"] for r in self.db.execute("SELECT name FROM kept_codespaces WHERE until>?", (now,))}

    def checked(self, due: str) -> set[str]:
        """The repositories that this run has looked at for forgotten work."""
        return {r["repo"] for r in self.db.execute("SELECT repo FROM checkups WHERE due=?", (due,))}

    def save_checkup(self, repo: str, due: str, result: dict) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO checkups(repo,due,at,result) VALUES(?,?,?,?)",
            (repo, due, time.time(), json.dumps(result)),
        )

    def last_checkup(self, repo: str) -> dict | None:
        row = self.db.execute(
            "SELECT result FROM checkups WHERE repo=? ORDER BY id DESC LIMIT 1", (repo,)
        ).fetchone()
        return json.loads(row["result"]) if row else None

    def started_full(self, due: str) -> set[str]:
        """The repositories whose full review of this week has begun."""
        return {r["repo"] for r in self.db.execute("SELECT repo FROM weekly_full WHERE due=?", (due,))}

    def mark_started_full(self, repo: str, due: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO weekly_full VALUES(?,?)", (repo, due))

    def retained(self, repo: str) -> list[tuple[str, str]]:
        """The branches to leave alone, each with the commit it had when somebody asked."""
        rows = self.db.execute("SELECT branch, sha FROM retained WHERE repo=?", (repo,))
        return [(r["branch"], r["sha"]) for r in rows]

    def retain(self, repo: str, branch: str, sha: str, agent: str) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO retained(repo,branch,sha,agent,at) VALUES(?,?,?,?,?)",
            (repo, branch, sha, agent, time.time()),
        )

    def release(self, retained: int) -> None:
        self.db.execute("DELETE FROM retained WHERE id=?", (retained,))

    def _check(self, review: int, findings: list[dict], prior: list[dict]) -> None:
        if any(f["severity"] not in SEVERITIES for f in findings):
            raise Refused("severity must be one of: " + ", ".join(SEVERITIES))
        if any(p["disposition"] not in DISPOSITIONS for p in prior):
            raise Refused("disposition must be one of: " + ", ".join(DISPOSITIONS))
        wanted = [f["id"] for f in self.open_findings(review)]
        # A full review may also say that an accepted risk is gone.
        rows = self.db.execute("SELECT number FROM findings WHERE review=? AND state='accepted'", (review,))
        accepted = {label(r["number"]) for r in rows}
        extra = [p["id"] for p in prior if p["id"] in accepted]
        given = [p["id"] for p in prior if p["id"] not in accepted]
        if sorted(wanted) != sorted(given) or len(set(extra)) < len(extra):
            raise Refused(
                "Give each earlier open finding exactly one disposition: "
                + (", ".join(wanted) or "none open")
            )

    def _answer(self, review: int, round_id: int) -> dict:
        row = self.db.execute("SELECT number,sha,state FROM rounds WHERE id=?", (round_id,)).fetchone()
        new = self.db.execute(
            "SELECT number FROM findings WHERE first_round=? AND review=? ORDER BY number", (round_id, review)
        )
        return {
            "round": row["number"],
            "sha": row["sha"],
            "verdict": row["state"],
            "new": [label(r[0]) for r in new],
        }

    def _next(self, table: str, review: int) -> int:
        return self.db.execute(
            f"SELECT coalesce(max(number),0)+1 FROM {table} WHERE review=?", (review,)
        ).fetchone()[0]

    def _transaction(self):
        return _Transaction(self.db)


FIELDS = ("kind", "severity", "title", "location", "evidence", "impact", "fix")


def label(number: int) -> str:
    return f"CR-{number:03d}"


class _Transaction:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def __enter__(self):
        self.db.execute("BEGIN IMMEDIATE")

    def __exit__(self, kind, *_):
        self.db.execute("ROLLBACK" if kind else "COMMIT")
