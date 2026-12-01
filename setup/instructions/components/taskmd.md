## taskmd

- Default the queue to `./docs/tasks` through `.taskmd.yaml` (`task-dir: ./docs/tasks`); when a project already configures `task-dir` or keeps `./tasks`, honour that instead of creating a second queue.
- Use the queue only for work spanning 4+ steps, sessions or dependencies, or deferred side requests; do a quick one-step action directly.
- Read `taskmd list` and `taskmd next --strict-priority` before choosing queued work; explicit user priorities outrank the recommendation, and phase ordering can affect readiness.
- Use `--root` for a checkout other than the current directory, `--parent` to attach subtasks, and `taskmd context --resolve` to load a task with its dependencies in one read.
- Record touches and consult `taskmd tracks` before parallel assignments; use shared scopes to prevent conflicting writers, not as a substitute for a clear handoff.
- Allow only the active orchestrator to change shared statuses; specialists report evidence and blockers without independently rewriting the queue.
- After compaction or a pause, recover by exact ID with `taskmd get <ID>`, read dependencies, and compare the task with real `git status` and `git diff` before continuing.
- Use `taskmd verify <ID>` and `taskmd validate --strict` as the acceptance evidence; verify runs each `type: bash` step and fails on the first non-zero exit.
- On native Windows, `taskmd verify` may report `exit_code: -1, duration: 0s` because there is no `sh` in `PATH`; run the task's `verify` command directly in PowerShell and record that result instead.
- Use `taskmd` from `~/.local/bin` (on `PATH`); quote paths with spaces, and create no duplicate status files, wrappers or scheduler.
