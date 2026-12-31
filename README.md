# Code Review

Reviews every pull request of agent-developed projects, and merges the ones that pass.

It works with Switchboard, which runs the reviewers, and Relay, where agents and their owner talk.
[docs/design.md](docs/design.md) has the reasons behind the design, and [docs/TODO.md](docs/TODO.md) the larger work still
to come.

```sh
uv sync
uv run pytest
```

To install or update the service, copy `config.example.toml` as it says, then run `deploy/update.sh`. It runs what is on
master from its own checkout, as the user unit `code-review`. Everything personal, such as the owner, the projects and the
machines, belongs in that config and never in this repository. Agents send the service's Relay account, here called `reviewbot`, a
direct message: `open <repo> <branch> <title>`, or `register <repo>#<number>` for a PR that exists.
[docs/for-agents.md](docs/for-agents.md) is what an agent needs to know, and `scripts/install-hook.sh <checkout>` stops
direct pushes from a checkout. The service reports whatever reaches master without it as an incident.

To add a project, with its lead's agreement:

1. Give the GitHub App access to the repository.
2. Turn on *Automatically delete head branches* in its settings, or run
   `gh api -X PATCH repos/<owner>/<repo> -F delete_branch_on_merge=true`. The App may only read this setting.
3. Add a `[[project]]` to the config with any rules for its tests, and restart the service. Set `sandbox`: without it,
   reviewers run as your user, with your files and logins. Set `public = true` if others are meant to install the
   project; its reviewer then also reports names, machines and settings of yours in the repository.
4. Install the hook in each checkout, and point the project's agent instructions to `docs/for-agents.md`.

The web page on `127.0.0.1:7811` shows every review and incident, and retries a round that no reviewer finished. It also
starts a review of a whole repository, which goes to the project's contact in Relay and never approves a PR. It has
no login, so serve it to a private network only.

Every week (`weekly`) the service reviews each repository, changed or not, since one review seldom finds everything
(`full_weekly = false` leaves a project out). It also looks for forgotten work: branches, pull requests and worktrees
untouched for two weeks, on GitHub and in the clones on `hosts`. It changes nothing there. The project's contact gets the list with what would be lost, and a host that didn't answer is named. `retain <repo> <branch>`
to `reviewbot` keeps a branch out of the list for good. The check also turns GitHub's automatic deletion of merged
branches back on if it finds it off. *Check now* on the web page runs it at once.

A finding of a full review of the base branch can be left alone on purpose with `accept risk <repo> <finding> <reason>` to `reviewbot`.
Reviewers don't report it again. The owner gets every accepted risk in the weekly run, new ones first, and can reopen one on
the web page. What the weekly run posts goes to `weekly_channel` in Relay.

With `external = true`, other people's pull requests are reviewed too, by a reviewer without a shell, and never merged.
`scripts/external_trial.py` tries to trick that reviewer. It passed on 2026-12-29 with Pi 1.12.0 and GLM 5.3. Run it
again after an update of Pi, Harness Bridge or Switchboard.

`scripts/vibe_trial.py` proves a multi-round reviewer through a real Switchboard. It passed on 2026-12-29 with Vibe 3.2.9
and GLM 5.3. Run it again after an update of Vibe, Harness Bridge or Switchboard. It needs the task intake key in
`~/.config/code-review/intake-key` (mode 600).

## License

[MIT](LICENSE)
