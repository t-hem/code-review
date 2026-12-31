# Design

Why the service is built the way it is. [README.md](../README.md) says how to run it.

```text
GitHub  <-- poll PRs, publish check, comment --  Code Review  -- launch, follow up, stop -->  Switchboard
                                                  |   ^    |
                             post, mention, files |   |    | SSH, read-only Git inventory
                                                  v   |    v
                                                Relay |   the machines with clones
                                                      |
                                    submit_review (MCP), called by the reviewer
```

It is one Python service with SQLite and a small web page, bound to localhost.

| Module | Does |
| --- | --- |
| `service` | One pass over every project: notices PRs and closed ones, starts rounds, and merges |
| `store` | The database: reviews, rounds, findings, blocking rules, migrations. Every change to it is made here, except to the `outbox` table |
| `reviewers` | Finds a place for a reviewer, starts it, follows it, reminds it and stops it |
| `reporter`, `report` | Say what became of a review, in Relay and on GitHub, and write the texts |
| `base_watch` | Reports what got onto a base branch without review |
| `instructions` | What a new reviewer is told |
| `github` | App authentication, polling, check runs, PR comments, opening and merging PRs |
| `switchboard` | Launches, follows up and stops reviewers |
| `relay` | Posts with attachments and mentions, and reads direct messages |
| `commands` | Carries out what those messages ask for |
| `outbox` | Messages to Relay and GitHub, retried apart from the reviews |
| `reviewer_mcp` | The tools a reviewer gets, with a token per review |
| `checkouts` | A bare mirror per repository and a new clone for every round. Git never runs in a clone after a reviewer had it |
| `packages` | Installs what a project's tests need, in a sandbox that reaches only package sites |
| `model_proxy` | The way from a reviewer's sandbox to its model. Switchboard starts it for each session |
| `weekly` | What is due every week: accepted risks, forgotten work and the full reviews |
| `hygiene`, `scan` | Find the forgotten work |
| `account` | Reads the GitHub account, with a token that can only read |
| `account_watch` | Says in Relay what needs a look there, every hour and every week. Never changes anything |
| `web` | The web page |

## Limits it works within

- **GitHub can't protect branches of private repositories on the free plan.** So the service merges, watches each base branch,
  and reports what got there without it. That stops mistakes, not a determined agent: agents run as their owner's user, and
  the pre-push hook can be skipped.
- **Polling**, since webhooks would need a public address.
- **The GitHub App** needs checks, pull requests, contents and workflows (write), and commit statuses and metadata (read).
  Workflows, because GitHub otherwise refuses to let an App merge a PR that changes a workflow file.
- **Relay doesn't recognize a repeated post.** After an unclear answer the service looks for its own marker in the channel.

## Reviewers

- A reviewer starts in a neutral folder and gets the checkout as a path to read. Started inside the checkout, Vibe would
  load the PR's own `AGENTS.md`, so a PR could instruct its reviewer.
- Switchboard's `report_result` ends the task and with it any follow-up, so each round is reported through our own
  `submit_review`. It can be repeated safely, and it names the round and the commit.
- Vibe can't be interrupted. A push during a review waits for the turn to end.
- With `sandbox` set, two things lead out of the reviewer's sandbox: our MCP tools, and `model_proxy`, which passes on
  requests to the model and adds the Vibe login outside. The login itself, SSH keys, local services and other files are not
  in there. `packages` installs what the tests need beforehand.
- Without it, the reviewer runs as your user with a full shell. It can read your credentials and the service's own keys.

## Rounds

A round is `reviewing`, then `clear`, `changes_requested`, `superseded` or `failed`.

- The check on GitHub passes only for the exact commit reviewed, and only from a valid `submit_review`.
- A push during a review replaces the round. Its findings are kept, and it approves nothing.
- A crash or timeout gets one more reviewer. Then the round has failed: the check stays blocked and the web page offers a retry.
- The service numbers the findings (`CR-001`) and applies the blocking rules, not the reviewer. A result that says nothing
  about an earlier open finding is refused.
- In our own pull requests critical, high and medium findings hold the merge. An answer from the author is stored with the
  round it answers. Once every finding that holds has one, the explanations go to the reviewer in a new round on the same
  commit. One that is still open after that needs a fix or a new answer. `later` needs no reviewer, only works for medium
  ones, and moves the finding to the lasting full review at the merge, so it isn't lost.
- In other people's pull requests only critical and high count, since a stranger can't answer in Relay.
- After 3 unsuccessful rounds the project's contact is asked to help. After 6, new pushes
  wait until the owner allows more.

## Quality findings

The reviewer also reports code that works but that a maintainer would question. Before this was built, three merged PRs were
reviewed 10 times each with and without these instructions. The known defects were found about equally often, so
they don't distract from defects. The same trial showed how much one review misses: a serious defect came up in 4 of 20.

## Merging

- It merges when the review of the current head is clear, the other checks pass and there is no conflict. The call names
  the reviewed commit, so GitHub refuses it if the branch moved.
- If the base changed files that the PR also touches, the combined result is reviewed first.
- It uses merge commits, so each step of the base branch is one merge by the service and anything else stands out.
- It never deploys. The author is told, and updates checkouts and restarts services.

## Pull requests from other people

A PR is ours only if its branch is in the repository itself and its author is in `trusted`, or the service opened it for an
agent. Everything else, and anything uncertain, is external.

- The origin is stored with the review when it starts and can't change later. The merger itself refuses external reviews.
- The text of external code could instruct a reviewer, so it must not reach one with a shell. These reviews use Pi with
  nothing but our tools, which read the commit from Git's storage. The code is never written out as files or run.
- The report goes on the PR only, because agents act on what they read in Relay. The post there has the verdict and a link.
- Anyone can open a PR, so all external reviews together have a daily limit.

## Changes that bypassed review

The service remembers a commit for each base branch and checks every new step against its own merges. Anything else, a force
push included, opens one incident and tells the project's contact. The owner closes it. Nothing is ever reverted.
