"""Reviews, their rounds and findings."""

import json
import sqlite3
import threading
import time

from .origin import OURS

SEVERITIES = ("critical", "high", "medium", "low")
BLOCKING = ("critical", "high")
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

# Each step takes the database from one version to the next, and SQLite's `user_version` counts those done. Only add to the
# end. The first says IF NOT EXISTS, since databases from before the numbering have all of it and version 0.
STEPS = [FIRST, SECOND]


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
            row = self.db.execute(
                "SELECT * FROM reviews WHERE repo=? AND branch=? AND pr IS NULL", (repo, branch)
            ).fetchone()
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
                "INSERT INTO rounds(review,number,sha,base,created) VALUES(?,?,?,?,?)",
                (review, self._next("rounds", review), current["sha"], current["base"], time.time()),
            )
            return True

    def unsuccessful(self, review: int) -> int:
        """How many rounds asked for changes, since the start or since the owner let it continue."""
        return self.db.execute(
            "SELECT count(*) FROM rounds o JOIN reviews r ON r.id=o.review"
            " WHERE r.id=? AND o.state='changes_requested' AND o.number>r.resumed",
            (review,),
        ).fetchone()[0]

    def resume(self, review: int) -> None:
        self.db.execute(
            "UPDATE reviews SET resumed=(SELECT coalesce(max(number),0) FROM rounds WHERE review=reviews.id) WHERE id=?",
            (review,),
        )

    def open_findings(self, review: int) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM findings WHERE review=? AND state='open' ORDER BY number", (review,)
        )
        return [{"id": label(r["number"]), **{k: r[k] for k in FIELDS}} for r in rows]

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
                self.db.execute(
                    f"INSERT INTO findings(review,number,first_round,{','.join(FIELDS)}) VALUES(?,?,?,?,?,?,?,?,?)",
                    (review, self._next("findings", review), row["id"], *(item[k] for k in FIELDS)),
                )
            blocking = self.db.execute(
                f"SELECT count(*) FROM findings WHERE review=? AND state='open' AND severity IN {BLOCKING}",
                (review,),
            ).fetchone()[0]
            state = "changes_requested" if blocking else "clear"
            self.db.execute(
                "UPDATE rounds SET state=?,summary=?,submission=? WHERE id=?",
                (state, summary, submission, row["id"]),
            )
            return self._answer(review, row["id"])

    def may_merge(self, review: int, head: str) -> bool:
        """Only our own PR, and only if its current head is the newest commit reviewed and came out clear."""
        row = self.db.execute("SELECT origin, pr, state FROM reviews WHERE id=?", (review,)).fetchone()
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

    def add_session(self, review: int, token: str) -> int:
        return self.db.execute(
            "INSERT INTO sessions(review,token,used) VALUES(?,?,?)", (review, token, time.time())
        ).lastrowid

    def end_session(self, session: int) -> None:
        self.db.execute("UPDATE sessions SET state='ended' WHERE id=?", (session,))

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
        new = self.db.execute("SELECT number FROM findings WHERE first_round=? ORDER BY number", (round_id,))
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


FIELDS = ("severity", "title", "location", "evidence", "impact", "fix")


def label(number: int) -> str:
    return f"CR-{number:03d}"


class _Transaction:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def __enter__(self):
        self.db.execute("BEGIN IMMEDIATE")

    def __exit__(self, kind, *_):
        self.db.execute("ROLLBACK" if kind else "COMMIT")
