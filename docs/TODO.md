# To do

Larger work that needs a plan first. Nothing here is urgent.

## Review the quality of the implementation, not only its correctness

Agents tend to stop once something works. The reviewer is told to report real defects only, so it keeps quiet about
code that works but is patched together. It should also raise what an experienced maintainer would question.

**What to look for**, in pull requests and even more in full reviews:

- Band-aids: a workaround that hides a symptom instead of fixing its cause.
- Special cases: hardcoded exceptions, magic values, branches for one scenario.
- Shortcuts: foreseeable cases left out, or work pushed onto a part that shouldn't do it.
- Defensive clutter: fallbacks, repeated checks, retries, sleeps or exception handling that hide failures.
- Against the grain: going around an existing abstraction, doing again what exists, or code in a surprising place.
- Layers of patches: fixes that are each reasonable, but together say that the original design needs another look. For a fix,
  read the surrounding code and the history of that behaviour. Repeated fixes, a growing list of exceptions or more and more
  coordination between parts are signs, even if this one change looks fine alone.
- Overengineering: abstractions, settings or dependencies out of proportion to the problem.
- Code shaped to satisfy one test or example instead of the general problem.
- Changes nobody explained, or outside the stated purpose.
- Leftovers: dead logic, abandoned compatibility paths, stale comments, temporary workarounds.

The question to ask is whether one would like to maintain this in six months, and how it would look if the whole problem had
been understood from the start. Such a finding needs no proof of a defect, but it does need the exact code, the reason for the
doubt and, if possible, a cleaner way. A wrong alarm now and then is fine. Personal style, formatting, imagined future
needs and findings made up to have some are not.

**How it could work:**

- A finding gets a category, `defect` or `quality`. Worth explaining is low, a real maintenance problem or an apparent
  workaround is medium. High only if it demonstrably causes wrong or unreliable behaviour.
- Medium and low don't block a merge today, so nobody has to answer. A medium quality finding would hold the merge until
  the author answers it: fixed, justified (with the reason), deferred (agreed, but separate work) or disputed. The reviewer then
  withdraws the finding or keeps it.
- Low ones need no answer, so that small remarks don't cost another round.

**To settle in the plan:**

- How an author answers without a push: a command to the service, a line in a commit message, or both.
- What happens if author and reviewer keep disagreeing. The rounds that already lead to the contact and then the owner fit.
- Whether a deferred finding is carried over to the project's full review, so that it isn't lost.
- The cost: a trial on past pull requests first, to see how many findings come up and how many are worth it.

## Publishing

1. **Choose a licence.** Without one nobody else may use the code.
2. **Installation from nothing**, tried on a clean machine: the GitHub App with its permissions, the Relay account, the
   Switchboard key and sandbox profile, and the config. It needs published versions of Relay and Switchboard.
3. **Assumptions in the code:** Linux with systemd, Vibe as the sandboxed reviewer and its model's host in `model_proxy`.
   Say so in the README, or make them settings.

## Structure

4. **Split up `service.py`** (over 900 lines). It finds pull requests, runs reviews, merges, watches default branches and
   the GitHub account, runs the weekly check and answers commands. Take the outer parts first, one PR each, when they are
   being changed anyway: the account watch, then the weekly check, then commands. Reviews and merging come last. No
   rewrite in one go.
5. **Keep state changes in `Store`.** `Service`, the web page and the reviewer's tools also run SQL of their own, so no
   single place shows how a round or review may change. Start with rounds and sessions, together with item 4.

## Speed

6. **One slow project holds up the others.** One loop does everything in turn: fetching, installing, launching and merging.
   So far it hardly shows, since nearly every round gets its reviewer within 30 seconds. An installation may take 5 minutes,
   though. Give each project a worker, with a limit on how many install at once, and merges in one project still one after
   the other. `_room`, which hands out the reviewers' places, isn't safe for several workers yet.

## Security

7. **The web page has no login.** Whoever can open it can do what only the owner can do in Relay. That is fine on a private
   network with one user. It needs a login before anyone else gets access.
