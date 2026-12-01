"""Workkit command line: install, update, check and uninstall."""

import argparse
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from workkit import catalog, config, env, packages, paths

_KEEP = {".env", "service.json", "cli.json", "tui.json"}

def _progress(message):
    print(f"workkit: {message}", file=sys.stderr, flush=True)

def _stamp():
    return datetime.now().strftime("%Y-%m-%d_%H%M%S")

def _command(package, entry, target):
    mcp, kind = package["mcp"], package["kind"]
    if kind == "local-mcp":
        command = [shutil.which("uv") or "uv", "run", "--no-project", "--isolated", "--offline"]
        for dependency in package["deps"]: command += ["--with", dependency]
        return command + ["--script", str(paths.data_dir() / entry.get("script", f"mcp/{package['script']}"))]
    if kind == "npm-cli" and mcp.get("entry"):
        return [shutil.which("node") or "node", str(paths.data_dir() / "npm" / package["id"] / mcp["entry"]),
                *mcp.get("args", [])]
    name = entry.get("bin") or package["bin"] + (".exe" if target.platform == "windows" else "")
    return [str(paths.bin_dir() / name), *mcp.get("args", [])]

def _server(package, entry, target):
    mcp = package["mcp"]
    if package["kind"] == "remote-mcp":
        desired = {"type": "remote", "url": mcp["url"], "headers": mcp.get("headers", {}), "oauth": mcp.get("oauth", False)}
    else:
        desired = {"type": "local", "command": _command(package, entry, target)}
    if mcp.get("disabled"): desired["disabled"] = True
    return desired

def _fresh_backup(config_dir):
    """Copy everything aside, then clear the config except the files OpenCode needs usable."""
    stamp = _stamp()
    backup, suffix = config_dir.parent / f"opencode_backup_{stamp}", 1
    while backup.exists():
        backup = config_dir.parent / f"opencode_backup_{stamp}-{suffix}"; suffix += 1
    backup.mkdir(mode=0o700)
    for entry in config_dir.iterdir():
        if entry.is_dir() and not entry.is_symlink(): shutil.copytree(entry, backup / entry.name, symlinks=True)
        else: shutil.copy2(entry, backup / entry.name, follow_symlinks=False)
    for entry in config_dir.iterdir():
        if entry.name in _KEEP: continue
        if entry.is_dir() and not entry.is_symlink(): shutil.rmtree(entry)
        else: entry.unlink()
    return backup

def _restore_fresh(config_dir, backup):
    """Put the pre-install config back, byte for byte, after a failed --fresh rebuild."""
    for entry in list(config_dir.iterdir()):
        if entry.is_dir() and not entry.is_symlink(): shutil.rmtree(entry)
        else: entry.unlink()
    for entry in backup.iterdir():
        target = config_dir / entry.name
        if entry.is_dir() and not entry.is_symlink(): shutil.copytree(entry, target, symlinks=True)
        else: shutil.copy2(entry, target, follow_symlinks=False)

def _run_hooks(enabled, installed, manifest, target):
    records = {}
    try:
        for package in enabled:
            if not package.get("post_install"): continue
            ident = package["id"]
            _progress(f"post_install: {ident}")
            try:
                records[ident] = packages._post_install(package, target)
            except packages.PackageError as exc:
                records[ident] = getattr(exc, "artifacts", ([], []))
                raise
    finally:
        changed = False
        for ident, (touched, servers) in records.items():
            entry = installed.get(ident)
            if entry is None: continue
            paths_created = sorted(set(entry.get("artifacts") or []) | set(touched))
            servers_created = sorted(set(entry.get("hook_servers") or []) | set(servers))
            if touched and entry.get("artifacts") != paths_created:
                entry["artifacts"] = paths_created; changed = True
            if servers and entry.get("hook_servers") != servers_created:
                entry["hook_servers"] = servers_created; changed = True
        if changed: catalog.save_manifest(paths.data_dir(), manifest)

def _sync(root, requirements, lock, target, *, fresh, update_mode, update_all=False):
    config_dir = paths.config_dir()
    config_dir.mkdir(parents=True, exist_ok=True)
    paths.prune_old(paths.bin_dir())
    manifest = catalog.load_manifest(paths.data_dir())
    installed = manifest["installed"]
    enabled = catalog.enabled(requirements)
    enabled_ids = {package["id"] for package in enabled}
    stale = [installed.pop(ident) for ident in set(installed) - enabled_ids]
    remove_plugins = {entry["plugin"] for entry in stale if entry.get("plugin")}
    remove_servers = {entry["mcp"] for entry in stale if entry.get("mcp")}
    remove_servers |= {name for entry in stale for name in entry.get("hook_servers") or []}
    if not fresh: packages.migrate_providers(config_dir)
    staged = []
    for package in enabled:
        ident = package["id"]
        if (update_mode and not update_all and package["kind"] == "skill"
                and packages.present(package, installed.get(ident, {}))): continue
        refresh = update_mode and (update_all or package["kind"] != "skill")
        _progress(f"{'update' if update_mode else 'install'}: {ident}")
        previous = installed.get(ident)
        entry = packages.stage(package, lock, target, previous=previous, refresh=refresh,
                               fresh=fresh, refresh_skill=update_all or not update_mode)
        for key in ("artifacts", "hook_servers"):
            if previous and previous.get(key): entry.setdefault(key, previous[key])
        installed[ident] = entry
        staged.append(entry)
    backup = None
    if fresh:
        _progress("install: fresh backup")
        backup = _fresh_backup(config_dir)
    # A failed hook restores the config after a destructive --fresh rebuild; a normal install
    # keeps the merged config, reports the error and leaves the pre-merge backup in place.
    try:
        for entry in stale:
            packages.remove(entry, target)
            _progress(f"removed {entry.get('kind')} package")
        for entry in staged: packages.publish(entry)

        values = env.parse()
        plugins, servers, disable, catalog_disabled = {}, {}, set(), set()
        for package in enabled:
            mcp, ident = package.get("mcp") or {}, package["id"]
            if package["kind"] == "npm-plugin":
                plugins[package["package"]] = f"{package['package']}@{catalog.version_of(package, lock)}"
            elif mcp:
                servers[mcp["name"]] = _server(package, installed.get(ident, {}), target)
                if mcp.get("disabled"): catalog_disabled.add(mcp["name"])
                missing = [name for name in package.get("env", []) if not env.present(name, values)]
                if missing:
                    disable.add(mcp["name"])
                    for name in missing: _progress(f"{ident}: {name} is not set; {mcp['name']} stays disabled")
        enable = set(manifest.get("env_disabled", [])) - disable - catalog_disabled
        manifest["env_disabled"] = sorted(disable)

        config_file = config.find_config(config_dir)
        # Snapshot the user's pre-merge config; hooks run later and must not leak into it.
        if not fresh: paths.backup_file(config_file, paths.data_dir() / "workkit-backups", _stamp())
        if config.update_config(config_file, plugins=plugins, servers=servers, remove_plugins=remove_plugins,
                                remove_servers=remove_servers, disable=disable, enable=enable):
            _progress("config: updated")
        if fresh or not update_mode or update_all:
            value = config.read_config(config_file)
            text = config.render_agents(root / "setup", target, config.active_instructions(enabled, value))
            if config.apply_agents(config_dir, text, paths.data_dir() / "workkit-backups", _stamp()):
                _progress("AGENTS.md: updated")
        catalog.save_manifest(paths.data_dir(), manifest)
        for note in packages.migrate(): _progress(note)
        _run_hooks(enabled, installed, manifest, target)
    except BaseException:
        if backup is not None:
            try: _restore_fresh(config_dir, backup)
            except OSError as exc: _progress(f"install: could not restore the previous config: {exc}")
            else: _progress("install: restored the previous config")
        raise
    if backup is not None: _progress(f"fresh backup: {backup}")

def _install_or_update(args, target, update):
    if update: paths.pull_clone()
    root = paths.repo_root()
    requirements = catalog.load_requirements(root)
    lock = catalog.load_lock(root)
    packages.resolve(root, requirements, lock, refresh=update, skills=update and getattr(args, "all", False))
    env.ensure_template(root)
    env.apply(env.parse())
    _sync(root, requirements, lock, target, fresh=getattr(args, "fresh", False), update_mode=update,
          update_all=getattr(args, "all", False))

def _check(target):
    root = paths.repo_root()
    requirements = catalog.load_requirements(root)
    lock = catalog.load_lock(root)
    manifest = catalog.load_manifest(paths.data_dir())
    config_dir = paths.config_dir()
    value = config.read_config(config.find_config(config_dir))
    servers = (value.get("mcp") or {}).get("servers") or {}
    plugin_names = {config.plugin_name(entry) for entry in value.get("plugins") or []}
    values = env.parse()
    failures, lines = [], [f"target: {target.platform}-{target.architecture}"]
    if not (config_dir / "AGENTS.md").is_file(): failures.append("AGENTS.md is missing")
    if str(paths.bin_dir()) not in os.environ.get("PATH", "").split(os.pathsep):
        lines.append(f"path: {paths.bin_dir()} is not in PATH")
    enabled = catalog.enabled(requirements)
    for package in enabled:
        ident = package["id"]
        entry = manifest["installed"].get(ident)
        mcp = (package.get("mcp") or {}).get("name")
        ok = entry is not None
        if ok:
            if package["kind"] == "npm-plugin": ok = entry.get("plugin") in plugin_names
            elif mcp: ok = mcp in servers and packages.present(package, entry)
            else: ok = packages.present(package, entry)
            expected = catalog.version_of(package, lock)
            actual = entry.get("version") or entry.get("commit")
            if ok and expected is not None and actual != expected:
                lines.append(f"{ident}: version {actual} != lock {expected}")
                ok = False
        if not ok:
            failures.append(ident)
            lines.append(f"{ident}: missing")
            continue
        status = " (disabled)" if mcp and (servers.get(mcp) or {}).get("disabled") else " (active)"
        lines.append(f"{ident}: ok{status if mcp else ''}")
        for name in package.get("env", []):
            if not env.present(name, values): lines.append(f"  {name}: missing (the MCP stays disabled)")
    for ident in sorted(set(manifest["installed"]) - {package["id"] for package in enabled}):
        leftovers = packages.artifacts(manifest["installed"][ident])
        suffix = f" ({', '.join(leftovers)})" if leftovers else ""
        lines.append(f"{ident}: pending removal{suffix}")
    lines.append("result: incomplete" if failures else "result: ok")
    print("\n".join(lines))
    return 1 if failures else 0

def _dirty(root):
    if not (root / ".git").exists(): return False
    status = subprocess.run(["git", "-C", str(root), "status", "--porcelain"], capture_output=True, text=True)
    log = subprocess.run(["git", "-C", str(root), "log", "@{u}..HEAD", "--oneline"], capture_output=True, text=True)
    return bool(status.stdout.strip()) or log.returncode != 0 or bool(log.stdout.strip())

def _uninstall_cli(clone_path):
    uv = shutil.which("uv")
    if not uv:
        if clone_path: shutil.rmtree(clone_path, ignore_errors=True)
        return
    if os.name != "nt" or paths.sandboxed():
        subprocess.run([uv, "tool", "uninstall", "opencode-workkit"], check=False)
        return
    script = (
        "import ctypes, shutil, subprocess, sys\n"
        "handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, int(sys.argv[2]))\n"
        "if handle: ctypes.windll.kernel32.WaitForSingleObject(handle, 15000)\n"
        "subprocess.run([sys.argv[1], 'tool', 'uninstall', 'opencode-workkit'])\n"
        "if sys.argv[3]: shutil.rmtree(sys.argv[3], ignore_errors=True)\n")
    subprocess.Popen([getattr(sys, "_base_executable", sys.executable), "-c", script, uv, str(os.getpid()), clone_path],
                     cwd=Path.home(), close_fds=True,
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)

def _uninstall(args, target):
    dev_root = Path(__file__).resolve().parents[1]
    if not args.force and (dev_root / "requirements.json").is_file() and _dirty(dev_root):
        print("workkit uninstall: blocked; the Workkit checkout has uncommitted or unpushed changes (use --force)", file=sys.stderr)
        return 1
    (paths.data_dir() / "workkit-manifest.json").unlink(missing_ok=True)
    shutil.rmtree(paths.data_dir() / "workkit-backups", ignore_errors=True)
    clone, clone_path = paths.cache_root(), ""
    if clone.exists() and clone.resolve() != dev_root.resolve():
        clone_path = str(clone)
        if os.name != "nt" or paths.sandboxed():
            shutil.rmtree(clone, ignore_errors=True); clone_path = ""
    _uninstall_cli(clone_path)
    print("workkit uninstall: removed the Workkit manifest, backups and CLI; OpenCode is untouched.")
    return 0

def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try: stream.reconfigure(errors="replace")
            except OSError: pass
    parser = argparse.ArgumentParser(prog="workkit",
                                     description="Install the OpenCode V2 environment from requirements.json.")
    parser.add_argument("--sandbox", help=argparse.SUPPRESS, default=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (("install", "install enabled packages and merge the OpenCode config"),
                       ("update", "refresh plugins, MCP servers and CLIs"),
                       ("check", "offline check of the installed environment"),
                       ("uninstall", "remove the Workkit CLI, cache clone and manifest")):
        command = commands.add_parser(name, help=text)
        command.add_argument("--sandbox", help=argparse.SUPPRESS, dest="sandbox_sub", default=argparse.SUPPRESS)
        if name == "install":
            command.add_argument("--fresh", action="store_true", help="back up ~/.config/opencode, then rebuild it")
        if name == "update":
            command.add_argument("--all", action="store_true", help="also refresh skills and AGENTS.md")
        if name == "uninstall":
            command.add_argument("--force", action="store_true", help="skip the checkout cleanliness check")
    args = parser.parse_args(argv)
    sandbox = getattr(args, "sandbox_sub", None)
    if sandbox is None: sandbox = getattr(args, "sandbox", None)
    if sandbox is not None:
        if not str(sandbox).strip():
            print("workkit: --sandbox requires a non-empty directory", file=sys.stderr)
            return 1
        paths.sandbox(sandbox)
    try:
        target = paths.detect_platform()
    except ValueError as exc:
        print(f"workkit: {exc}", file=sys.stderr)
        return 1
    try:
        if args.command == "install": _install_or_update(args, target, update=False)
        elif args.command == "update": _install_or_update(args, target, update=True)
        elif args.command == "check": return _check(target)
        else: return _uninstall(args, target)
    except (catalog.CatalogError, config.ConfigError, env.EnvironmentError,
            packages.PackageError, OSError, subprocess.CalledProcessError) as exc:
        print(f"workkit {args.command}: {env.redact(str(exc))}", file=sys.stderr)
        return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
