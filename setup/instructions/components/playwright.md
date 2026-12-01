## playwright

- Browser work uses the bundled `x-playwright-cli` skill and the `playwright-cli` executable in `~/.local/bin` (on `PATH`); read that skill before driving a page instead of guessing flags.
- Start a browser session only for a concrete verification the user asked for, and close it afterwards; a page screenshot is evidence, not a substitute for reading the DOM state you assert on.
- Browser runtimes are not installed by Workkit: a missing browser is a reported limitation, not something to install silently mid-task.
