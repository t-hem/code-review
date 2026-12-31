# To do

Larger work that needs a plan first, mostly from an outside review of the whole repository on 2026-12-30. The bugs that
review found are fixed. Nothing here is urgent.

## Structure

1. **Split up `service.py`** (over 900 lines). It finds pull requests, runs reviews, merges, watches default branches and
   the GitHub account, runs the weekly check and answers commands. Take the outer parts first, one PR each, when they are
   being changed anyway: the account watch, then the weekly check, then commands. Reviews and merging come last. No
   rewrite in one go.
2. **Keep state changes in `Store`.** `Service`, the web page and the reviewer's tools also run SQL of their own, so no
   single place shows how a round or review may change. Start with rounds and sessions, together with item 1.
3. **Numbered database migrations** with SQLite's `PRAGMA user_version`, instead of asking for each column at every start.
   Do this before the next column is added. The live database has all of today's columns and version 0, so the first
   numbered step must accept that.

## Speed

4. **One slow project holds up the others.** One loop does everything in turn: fetching, installing, launching, merging and
   sending messages. So far it hardly shows: up to 2026-12-30 nearly every round got its reviewer within 30 seconds. An
   installation may take 5 minutes, though. First give message delivery its own loop. Then give each project a worker, with
   a limit on how many install at once, and merges in one project still one after the other. `_room`, which hands out the
   reviewers' places, isn't safe for several workers yet.

## Decisions for Thomas

5. **Accepted risk.** A finding of a full review can only be resolved, still open or withdrawn, so a known problem that is
   left alone on purpose comes back every week. Proposal: `accepted` with a reason, which only Thomas can set. Reviewers
   are told about it and raise it again only if the code around it changed. Open question: may a project's lead do it too?
6. **Proof that tests ran.** A PR can merge although its packages didn't install or its tests didn't run. The reviewer only
   says so in its summary. Proposal: `submit_review` gets a field for the tests (passed, failed, not run, and why), and a
   project can require `passed` to merge. Candidates are Switchboard and Harness Bridge.
7. **The web page has no login.** Whoever can open it can do what only Thomas can do in Relay: accept an incident and
   allow more rounds. That is fine while only his own devices are on the tailnet. Otherwise use the name that
   Tailscale Serve passes on.
8. **Thomas's name is in the code** (`command` and `_escalate` in `service.py`). It only matters if others are to run this
   app. Then it becomes a setting.
