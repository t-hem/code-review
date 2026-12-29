# Code Review

Reviews every pull request of agent-developed projects, and merges the ones that pass. See [PLAN.md](PLAN.md).

**Status:** milestone 0. The review store, the reviewer's MCP tools and the Switchboard client exist. Clients for GitHub and
Relay are tested against fakes only. The service that joins them is not written yet, so nothing is reviewed or merged.

```sh
uv sync
uv run pytest
```

`scripts/vibe_trial.py` proves a multi-round reviewer through a real Switchboard. It passed on 2026-12-29 with Vibe 3.2.9
and GLM 5.3. Run it again after an update of Vibe, Harness Bridge or Switchboard. It needs the task intake key in
`~/.config/code-review/intake-key` (mode 600).
