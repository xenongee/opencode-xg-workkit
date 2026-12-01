## jscpd

- Duplicate-code analysis is opt-in: run `jscpd` from `~/.local/bin` (on `PATH`) on a large diff or a suspected copy-paste area only, and read its report as a signal for review, never as a merge gate.
- Prefer removing the duplication over silencing the threshold, and never raise `--min-tokens` just to make a report clean.
