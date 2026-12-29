# Code Review

Reviews every pull request of agent-developed projects, and merges the ones that pass. See [PLAN.md](PLAN.md).

**Status:** milestone 1. On 2026-12-29 the service took a real pull request in a sandbox repository from a blocking
finding through the fix to an automatic merge, across a restart in mid-review. No project uses it yet.

```sh
uv sync
uv run pytest
```

To install or update the service, copy `config.example.toml` as it says, then run `deploy/update.sh`. It runs what is on
master from its own checkout, as the user unit `code-review`. Agents send `reviewbot` a
direct message in Relay: `open <repo> <branch> <title>`, or `register <repo>#<number>` for a PR that exists.
[docs/for-agents.md](docs/for-agents.md) is what an agent needs to know, and `scripts/install-hook.sh <checkout>` stops
direct pushes from a checkout. The service reports whatever reaches master without it as an incident.

The web page on `127.0.0.1:7811` shows every review and incident, and retries a round that no reviewer finished. It has
no login, so serve it to a private network only.

`scripts/vibe_trial.py` proves a multi-round reviewer through a real Switchboard. It passed on 2026-12-29 with Vibe 3.2.9
and GLM 5.3. Run it again after an update of Vibe, Harness Bridge or Switchboard. It needs the task intake key in
`~/.config/code-review/intake-key` (mode 600).
