# Code Review

Reviews every pull request of agent-developed projects, and merges the ones that pass. See [PLAN.md](PLAN.md).

**Status:** milestone 2, the pilot. Since 2026-12-29 it reviews and merges its own pull requests and Job Finder's.

```sh
uv sync
uv run pytest
```

To install or update the service, copy `config.example.toml` as it says, then run `deploy/update.sh`. It runs what is on
master from its own checkout, as the user unit `code-review`. Agents send `reviewbot` a
direct message in Relay: `open <repo> <branch> <title>`, or `register <repo>#<number>` for a PR that exists.
[docs/for-agents.md](docs/for-agents.md) is what an agent needs to know, and `scripts/install-hook.sh <checkout>` stops
direct pushes from a checkout. The service reports whatever reaches master without it as an incident.

To add a project, with its lead's agreement:

1. Give the GitHub App access to the repository.
2. Turn on *Automatically delete head branches* in its settings, or run
   `gh api -X PATCH repos/<owner>/<repo> -F delete_branch_on_merge=true`. The App may only read this setting.
3. Add a `[[project]]` to the config with any rules for its tests, and restart the service.
4. Install the hook in each checkout, and point the project's agent instructions to `docs/for-agents.md`.

The web page on `127.0.0.1:7811` shows every review and incident, and retries a round that no reviewer finished. It also
starts a review of a whole repository, which goes to the project's contact in Relay and never approves a PR. It has
no login, so serve it to a private network only.

With `external = true`, other people's pull requests are reviewed too, by a reviewer without a shell, and never merged.
`scripts/external_trial.py` tries to trick that reviewer. It passed on 2026-12-29 with Pi 1.12.0 and GLM 5.3. Run it
again after an update of Pi, Harness Bridge or Switchboard.

`scripts/vibe_trial.py` proves a multi-round reviewer through a real Switchboard. It passed on 2026-12-29 with Vibe 3.2.9
and GLM 5.3. Run it again after an update of Vibe, Harness Bridge or Switchboard. It needs the task intake key in
`~/.config/code-review/intake-key` (mode 600).
