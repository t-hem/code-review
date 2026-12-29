# Code Review

Reviews every pull request of agent-developed projects, and merges the ones that pass. See [PLAN.md](PLAN.md).

**Status:** milestone 0. The review store, the reviewer's MCP tools and the Switchboard client exist. Nothing talks to
GitHub or Relay yet, and nothing merges.

```sh
uv sync
uv run pytest
```

`scripts/vibe_trial.py` proves a multi-round reviewer through a real Switchboard. It needs the task intake key in
`~/.config/code-review/intake-key` (mode 600).
