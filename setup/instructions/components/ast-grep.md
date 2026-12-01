## ast-grep

- Structural search and rewrite: reach for `ast-grep run -p '<pattern>' -l <lang>` (or `ast-grep run -p '<pattern>' -l <lang> --json`) before regex grep whenever the query is about syntax; keep `grep` for literals, configuration and generated files.
- The installed executable is `ast-grep` (`ast-grep.exe` on Windows), placed in `~/.local/bin`, which is on `PATH`; scripts and instructions must call it by that name rather than assuming a short alias.
- Prove a pattern on one known file with `--json` before rewriting; use `-U` only for an intentional multi-node rewrite and review the diff rather than trusting the exit status.
