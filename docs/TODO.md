# To do

Larger work that needs a plan first. Nothing here is urgent.

## Publishing

1. **Installation from nothing**, tried on a clean machine: the GitHub App with its permissions, the Relay account, the
   Switchboard key and sandbox profile, and the config. It needs published versions of Relay and Switchboard.
2. **Assumptions in the code:** Linux with systemd, Vibe as the sandboxed reviewer and its model's host in `model_proxy`.
   Say so in the README, or make them settings.

## Structure

3. **Split up `service.py`** (over 900 lines). It finds pull requests, runs reviews, merges, watches default branches and
   the GitHub account, runs the weekly check and answers commands. Take the outer parts first, one PR each, when they are
   being changed anyway: the account watch, then the weekly check, then commands. Reviews and merging come last. No
   rewrite in one go.
4. **Keep state changes in `Store`.** `Service`, the web page and the reviewer's tools also run SQL of their own, so no
   single place shows how a round or review may change. Start with rounds and sessions, together with item 3.

## Speed

5. **One slow project holds up the others.** One loop does everything in turn: fetching, installing, launching and merging.
   So far it hardly shows, since nearly every round gets its reviewer within 30 seconds. An installation may take 5 minutes,
   though. Give each project a worker, with a limit on how many install at once, and merges in one project still one after
   the other. `_room`, which hands out the reviewers' places, isn't safe for several workers yet.

## Security

6. **The web page has no login.** Whoever can open it can do what only the owner can do in Relay. That is fine on a private
   network with one user. It needs a login before anyone else gets access.

## Maybe

Undecided. Test before building.

- **A second reviewer with a different model.** One review misses a lot: in a trial with 20 reviews of the same change, a
  serious defect came up in 4. Two different models probably find different things more often than one model asked twice,
  but that is a guess to test first. Options: GLM 5.3 and DeepSeek Flash, both in Vibe, or one reviewer in Vibe and one in
  Pi. It could be for every PR or only for the weekly full review. It costs about twice as much, and the findings of both
  need merging so that none is reported twice.
