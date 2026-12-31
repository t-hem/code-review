# Code Review: implementation plan

> This is the original plan and is no longer updated. Parts of it describe the state before the service was built.
> [README.md](README.md) describes the service as it is, and [docs/TODO.md](docs/TODO.md) what is still to come.

Approved by Thomas, 2026-12-29. Based on the agent handoff and on the Switchboard, Relay and Harness Bridge code as of that day.
@Sentry and @Wren answered the contract questions from their code.

## Decisions (Thomas, 2026-12-29)

- Agents create branches, commit and submit PRs. Code Review runs the review and **merges approved PRs automatically**,
  so fixes can land while he is asleep. Agents are told never to merge.
- No paid GitHub plan and no strict gate. Code Review watches each default branch, records any change it didn't merge as
  an incident, and tells the project's contact in Relay. A local pre-push hook can also stop direct pushes to `master`.
- Pilot first, then one repository at a time.
- Reviewer: Vibe with GLM 5.3. Later, choose a reviewer model that differs from the one that wrote the code.
- The reviewer may run as his user, with the credential risk below, for PRs from him and his agents.
- A PR from anyone else is reviewed on each update and nothing more: no fixes and never a merge.

## What the live systems already give us

| Need | Status | Detail |
| --- | --- | --- |
| Launch a reviewer | Ready | `POST /tasks` with a source, harness, model, `cwd`, prompt and our own MCP server. No Switchboard change is needed on tom-ai-machine, the only host that accepts submissions. Reviewers on other hosts, or fixed harness flags, need a profile in tom-ai-machine's `host.json`, which must then also list our MCP URL and allowed directories. |
| Same reviewer across rounds | Works, with one rule | Follow-ups go to `/tasks/{id}/sessions/{id}/deliveries`, up to 32,768 characters. The first `report_result` completes the task, after which follow-ups are refused and our MCP server is cut off. So each round is reported through **our** `submit_review` tool, and `report_result` is not called before the PR closes. |
| Idle reviewers | Works | An open terminal holds one of the source's slots until it exits. The limit is 30 per source, so we need a cap and an idle timeout, and we stop each task when its PR closes. |
| Reviewer dies | Fallback | The intake API cannot resume a conversation. We stop the old task to free its slot, then launch a new one with new IDs and the finding history in its prompt. |
| Restricted reviewer | Built | A task that names a sandbox runs in it or not at all: no network, no logins, and only its own folder to write. Without one it runs as Thomas's user and can reach his Git and SSH credentials. |
| Post with attachment and mention | Ready | An external agent with a token and `relay-client`. Reviewer tasks do not join Relay, so only the service posts. |
| Knowing whether a mention landed | Ready | `structuredContent.wakes` gives a status per recipient. `not_requested` or `failed` means fall back to the owner. An offline author sees the post when they return. |
| Safe resend to Relay | Gap | Relay does not recognize repeats. We search the channel for our own marker before resending. |
| Author identity | Ready | Relay sets `sender_id` on every DM from the authenticated caller. It proves who sent the DM, not who wrote the PR, so the PR is checked on GitHub too. We store the ID, since names can change. |
| Project owner | Ready | `get_application_contact`, by application name, so we keep a map from repository to application. For Lumi that is @Lookout. |
| Local Git state on each host | Ready | Non-interactive SSH works from tom-ai-machine to both other hosts. Switchboard's session list leaves out tasks and later directory changes, so a worktree missing from it is not proof that it is unused. |

## Constraints that shape the rollout

1. **Nobody uses PRs today.** The six main repositories took about 300 commits in the last 7 days, nearly all pushed
   directly to `master`, and no `master` is protected. Turning the gate on changes how every agent works.
2. **GitHub cannot enforce rules on the private repositories** (`AI`, `debt-tracker`) on the free plan. A GitHub App
   can still review and merge there at no cost, so every repository gets the same flow: instructions, the hook and
   detection. GitHub rules on the public ones are an optional extra.
3. **Agents on tom-ai-machine have no `gh` login,** and don't need one. They push a branch over SSH, and the service
   opens the PR and merges it.
4. **This stops mistakes, not a determined agent.** Agents run as the account owner's user, and a hook can be skipped.
   Detection is what catches the rest.

## Architecture

One Python service (uv, FastAPI, SQLite) with a small server-rendered web UI, on tom-ai-machine as a systemd user
unit, bound to localhost and published through Tailscale Serve. Python because Relay's client is Python.

```text
GitHub  <-- poll PRs, publish check, comment --  Code Review  -- launch, follow up, stop -->  Switchboard
                                                  |   ^    |
                             post, mention, files |   |    | SSH, read-only Git inventory
                                                  v   |    v
                                                Relay |   the three hosts
                                                      |
                                    submit_review (MCP), called by the reviewer
```

| Module | Does |
| --- | --- |
| `github` | App authentication, polling, check runs, PR comments, opening PRs |
| `switchboard` | Launch, deliver, poll, stop; handles 409, 429 and 502 `unknown` as documented |
| `relay` | Posting, attachments, wake results, commands by DM |
| `reviews` | State machine, rounds, findings, blocking rules, eligibility |
| `merger` | Merges approved PRs, one at a time per repository |
| `guard` | Watches default branches, opens and closes incidents |
| `reviewer_mcp` | `get_review_context` and `submit_review`, with a token per review |
| `checkouts` | Bare mirror per repository and a separate clone for every round of a review, with no remote. Git never runs in a clone after a reviewer had it |
| `packages` | Installs what a project's tests need, in a sandbox that reaches only package sites |
| `model_proxy` | The way from a reviewer's sandbox to its model. Started by Switchboard for each session |
| `outbox` | Deliveries to Relay and GitHub, retried separately from inference |
| `hygiene` | Weekly inventory, candidates, retention decisions |
| `account` | The GitHub account, with a token that can only read: codespaces and visibility every hour; Actions, artifacts, schedules and billing every week. Only reports |
| `web` | Reviews, manual start, schedule, retained branches, failures |

**Data.** `projects`, `reviews` (one per PR or manual run), `rounds` (unique on review and head SHA), `findings`,
`finding_events`, `sessions`, `outbox` (unique key per message), `branches`, `retentions` (bound to a commit), `merges`, `incidents`.

**GitHub.** A free GitHub App, installed on each repository, gives the service its own identity to open PRs, publish
the `code-review` check and merge. Polling, since webhooks would need a public address. Permissions: checks, pull
requests, contents and workflows (write), commit statuses and metadata (read). Workflows, because GitHub otherwise
refuses to let an App merge a PR that changes a workflow file.

**Reviewer.** Vibe 3.2.9 with the model alias `glm-5-3`, on tom-ai-machine. Harness and model are settings per project,
and each review stores the author's model from Relay, ready for the later rule.

- It starts in a neutral directory and gets the checkout as a path to read. Started inside the checkout, Vibe may stop
  at its folder-trust prompt, and once trusted it would load the PR's own `AGENTS.md`, so a PR could instruct its reviewer.
- Its prompt forbids pushing, merging, `report_result` before the end, and Switchboard's `request_approval`,
  `request_task` and `request_escalation`. A task that reads `paused` or `stalled` is shown as needing attention.
- Vibe cannot be interrupted. A push during a review waits for the turn to end, and the SHA in `submit_review` decides.
- `submit_review` saves first, answers well within 30 seconds, and can be repeated safely for the same review and SHA.
- **With `sandbox` set for a project**, its reviewers run in a Switchboard sandbox. Two things lead out of it: our MCP
  tools, and `model_proxy`, which passes on requests to the model and adds the Vibe login outside. The login itself, SSH
  keys, local services and other files are not in there. `packages` installs what the tests need beforehand, in a
  second sandbox that reaches only the package sites and holds no key.
- **Without it**, as accepted for the pilot, the reviewer runs as his user with a full shell and can read his Git and SSH
  credentials and the service's own keys. It could also change the service's files, so the rule that git never runs in a
  clone a reviewer had only holds with a sandbox. Projects move over one at a time.

### Round states

`queued → launching → reviewing → reported → clear | changes_requested`, plus `superseded` and `failed`.

- The check is created as in progress when a round is queued. It passes only for the exact SHA reviewed, only if that
  SHA is still the PR's head, and only from a valid `submit_review`.
- A push during a review marks the round superseded. Its findings are kept, and it approves nothing.
- A crash, timeout or malformed result becomes `failed`: the check stays blocked and the web UI offers a retry.
- After a restart the service compares open PRs, Switchboard tasks and the outbox before it launches anything.

### Automatic merge

- Merges when the review of the current head is clear, other checks pass and the PR has no conflict. The merge call
  names the reviewed SHA, so GitHub refuses it if the branch moved.
- If the base changed files that the PR also touches, the reviewer first checks the combined result.
- A conflict wakes the author, who updates the branch, which triggers a new round.
- Uses merge commits, so each step of `master` is one merge by the service and anything else stands out.
- After the merge the author is woken with the merge commit, because updating checkouts and restarting services stays
  with the project's agent. The service never deploys.
- `merge = false` for a project in the config, and a restart, stops its merges and keeps its reviews running.

### PRs from other people

A PR is **ours** only if its branch is in the repository itself (not a fork) and its author is an account on the
configured list, or the service opened it for an agent. Everything else is **external**, and so is anything uncertain.

- The origin is stored with the review when it starts and cannot be changed to ours later, in the UI either.
- Each update gets a review, posted on the PR and in Relay. Nobody is asked to fix anything, and the merger refuses
  external reviews itself instead of relying on the steps before it. Thomas can still merge one by hand.
- External code must not reach a reviewer that has a shell and Thomas's credentials, since its text could instruct that
  reviewer. These reviews use Pi with nothing but our tools, which read the commit from git's storage. The PR's code is
  never written out as files or run. Switchboard refuses the task if it can't limit Pi like this.
- The report goes on the PR only. The Relay post has the verdict and a link, because agents act on what they read there.
- The reviewer still sees Pi's own system prompt, which names Thomas's machines and user. It holds no Relay messages.
- Anyone can open a PR, so all external reviews together get 20 rounds a day (`external_per_day`).

### Changes that bypassed review

`guard` starts from a recorded commit per repository, then checks every new step of the default branch against the
service's own merges. Anything else, a force push included, opens one incident with the commits and their author, and
alerts the project's contact in #general. It closes when Thomas accepts it. The
service never reverts anything.

### Findings

The reviewer submits severity, location, evidence, impact, suggested fix and, for earlier findings, a disposition. The
service assigns the IDs (`CR-001`), so a reviewer cannot renumber them. A round that leaves an open finding without a
disposition is rejected and the reviewer is asked to complete it. The service, not the reviewer, applies the blocking rules.

### Author identity

An agent DMs the service: `open <repo> <branch> <title>`, or `register <repo>#<n>` for a PR that exists. These are fixed
commands with no model behind them. An unregistered PR goes to the project's owner.

## Milestones

**0. Setup.** Repository skeleton, tests in CI. Thomas creates the GitHub App and the Relay external agent, and puts
their credentials and the Switchboard intake key in the service's private config file. Then prove the
reviewer with a throwaway repository, since no Vibe task or follow-up delivery has been stored on this host: first prompt,
`submit_review`, a second round that remembers the first, a delivery while busy, a killed process, a stop, and a checkout
that contains an `AGENTS.md`. *Passed on 2026-12-29, all 14 checks.* The credentials are still to come.

**1. One complete PR cycle in a test repository.** Open, review, blocking finding, author woken, fix, same reviewer
resumed, finding resolved, check passes, automatic merge. Includes the state machine, outbox and restart recovery.
*Done when:* the handoff's first three acceptance tests pass, including a push during review, duplicate events, a Relay
outage and a killed reviewer. *Done on 2026-12-29:* the cycle and a restart in mid-review for real, a killed reviewer
in the Vibe trial, and the rest against fakes.

**2. Pilot.** This repository, then one app. Default branch watch and incidents, agent instructions, pre-push hook,
web UI with history, failures and retry. Idle reviewer timeout, round limit, escalation, and the restricted reviewer for
external PRs. *Done when:* real changes from the pilot's lead have merged unattended, a deliberate direct push raised an
incident, and an external test PR was reviewed twice and not merged. *The external test passed on 2026-12-29.*

**3. Manual full review.** On the web page: project, branch and an optional focus, with the project's own reviewer. A
branch has one lasting full review, so each run gives every finding still open a disposition, which the weekly review
needs too. It has no PR, so it publishes no check and can never merge. *Done when:* it works without a PR and mentions
the owner.

**4. Weekly review and hygiene.** Schedule, carried-forward findings, inventory over SSH, unreachable hosts listed
first, retention by DM or web UI. It also checks that every
repository still deletes the branch of a merged pull request, turns that back on if it is off, and reports that it did.
The App can only read the setting, so turning it on uses Thomas's `gh` login. *Done when:* an abandoned branch is flagged, an offline host is reported, and a
retained demo stays quiet.

**5. Wider rollout and cleanup.** Remaining repositories one at a time, each agreed with its lead (Switchboard and
Harness Bridge: a date agreed with Sentry). Local branch cleanup
last, only under every condition in the handoff, starting in report-only mode.

Each milestone uses unit tests with fake GitHub, Switchboard and Relay servers, then a run against the real ones.

## Defaults I will use unless told otherwise

| Topic | Default |
| --- | --- |
| Blocking severities | Critical and high block. Medium and low are reported and don't stop the automatic merge. |
| Escalation | To the project owner after 3 unsuccessful rounds. After 6, new pushes wait until Thomas allows more. |
| Exceptions | Only Thomas, in the web UI, with a reason that is kept |
| Idle reviewer | Closed after 24 hours. A later push starts a new one with the finding history. |
| Weekly review | Sunday night, with branches inactive for 14 days |
| Public repositories | The PR comment has findings only. Host paths and Relay context stay in the Relay report. |
| Base branch moves | A new check only if it touched the same files. The report records the base. |
| `harness-bridge` `dist` branch | Not watched, because its release script pushes to it |
| Code Review is down | PRs wait. Log Monitor watches the service. Only Thomas may merge around it. |

## Still to settle

Which app joins the pilot after this repository, and when each lead moves over. No answer is needed to start.

**Possible later requests to other apps**, none needed to start: task resume and a read-only session list in
Switchboard, tool policy for Claude tasks, and an idempotency key for Relay messages.
