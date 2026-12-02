# x-workkit

A thin OpenCode V2 plugin. It contributes exactly three things:

- **Agent guidance.** A short role hint is appended to the `build`, `plan`, `explore` and
  `general` system prompt on every request, and the `explore`/`general` descriptions are
  rewritten so `build` knows when to delegate. `build` also gains `ask` rules for
  `git push*`, `git reset --hard*` and `git clean -*f*`; those commands stay available,
  but are never automatic.
- **Five commands.** `/x-plan`, `/x-spec`, `/x-tasks`, `/x-execute`, `/x-review`. Each is a
  prompt, not an implementation: it names what to read, which tools to prefer when
  available, and where to stop.
- **A task frame.** `/x-execute <boundary>` stores the boundary in plugin storage keyed by
  session. The frame is injected only for the `build` agent, is re-appended after compaction,
  is replaced by the next `/x-execute`, is released by `/x-execute done`, and is dropped by
  `/x-plan`, `/x-spec`, `/x-tasks` and `/x-review`. It expires after 12 hours and never
  reaches a subagent, which runs under its own child session ID.

Tested against OpenCode `v2.3.0` with `@opencode/plugin` `2.4.3`. On that version
`agent.instructions` does not reach a primary agent's system prompt, so role hints are
injected through the `context` and `compaction` session hooks instead.

`npm run typecheck` is the only build step; there is nothing to compile or bundle.

[Unlicense](LICENSE)
