# OpenCode Workkit

Sets up a personal OpenCode V2 environment (plugins, MCP servers, CLIs, skills, and `AGENTS.md`) into native OpenCode directories and `~/.local/bin`.

- **[requirements.json](requirements.json)** — hand-edited catalog (`"enabled": false` parks a package; `"mcp": {"disabled": true}` installs an MCP disabled by default; `"post_install": [{"run": "..."}]` runs a package-owned setup command after installation and the config merge, and files/servers it creates are recorded in the manifest and removed with the package).
- **[requirements-lock.json](requirements-lock.json)** — pinned versions and SHA-256 hashes, updated automatically.
- **`~/.config/opencode/.env`** — API keys (created from `.env.example`; empty file skips OS environment writes).

## Install & Use

Requires Python 3.12+, `uv`, Git, Node.js 22.18+, and npm. Clone into `~/.cache/opencode-xg-workkit` (pulled by `update`, removed by `uninstall`):

```sh
git clone https://github.com/xenongee/opencode-xg-workkit ~/.cache/opencode-xg-workkit
uv tool install -e ~/.cache/opencode-xg-workkit
```

*(Or `uv tool install git+https://github.com/xenongee/opencode-xg-workkit` — Workkit clones into `~/.cache/opencode-xg-workkit` automatically on first run.)*

```sh
workkit install          # install enabled packages and merge ~/.config/opencode
workkit install --fresh  # back up ~/.config/opencode to opencode_backup_<ts> and rebuild
workkit update           # git pull cache clone + update plugins, MCPs, and CLIs
workkit update --all     # also update skills and regenerate AGENTS.md
workkit check            # fast offline status check
workkit uninstall        # remove Workkit CLI, ~/.cache/opencode-xg-workkit, and manifest (keeps OpenCode intact)
```

## Paths

- `~/.config/opencode/` — `opencode.json(c)`, `.env`, `AGENTS.md`, `plugins/`, `skills/`
- `~/.local/bin/` — CLI and MCP binaries/wrappers (`on PATH`)
- `~/.local/share/opencode/` — `mcp/`, `npm/`, `workkit-manifest.json`, `workkit-backups/`
- `~/.cache/opencode-xg-workkit/` — managed repository clone

License: [Unlicense](LICENSE).
