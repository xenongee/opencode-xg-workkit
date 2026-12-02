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
        if paths.is_link(entry):
            try:
                os.symlink(os.readlink(entry), backup / entry.name, target_is_directory=entry.is_dir())
            except OSError:
                _progress(f"install: skipped backup of linked {entry.name}")
        elif entry.is_dir():
            shutil.copytree(entry, backup / entry.name, symlinks=True)
        else:
            shutil.copy2(entry, backup / entry.name, follow_symlinks=False)
    for entry in config_dir.iterdir():
        if entry.name in _KEEP: continue
        paths.remove_path(entry)
    return backup

def _restore_merged(config_file, agents_file, backup_dir):
    restored = []
    for target in (config_file, agents_file):
        saved = backup_dir / target.name
        if saved.is_file():
            paths.atomic_write(target, saved.read_bytes(), 0o600)
            restored.append(target.name)
    return restored

def _run_hooks(enabled, target):
    for package in enabled:
        if not package.get("post_install"): continue
        _progress(f"post_install: {package['id']}")
        packages.post_install(package, target)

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
    packages.migrate_providers(config_dir)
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
        entry.pop("artifacts", None)
        creates = sorted({path for step in package.get("post_install", []) for path in step.get("creates", [])})
        if creates: entry["creates"] = creates
        else: entry.pop("creates", None)
        installed[ident] = entry
        staged.append(entry)
    stamp = _stamp()
    backups = paths.data_dir() / "workkit-backups"
    config_file = config.find_config(config_dir)
    # Snapshot the two files a failed hook may leave changed; hooks run after the merge.
    paths.backup_file(config_file, backups, stamp)
    paths.backup_file(config_dir / "AGENTS.md", backups, stamp)
    backup = None
    if fresh:
        _progress("install: fresh backup")
        backup = _fresh_backup(config_dir)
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
    enable = (set(manifest.get("env_disabled", [])) | set(manifest.get("catalog_disabled", []))) - disable - catalog_disabled
    manifest["env_disabled"] = sorted(disable)
    manifest["catalog_disabled"] = sorted(catalog_disabled)

    if config.update_config(config_file, plugins=plugins, servers=servers, remove_plugins=remove_plugins,
                            remove_servers=remove_servers, disable=disable, enable=enable):
        _progress("config: updated")
    if fresh or not update_mode or update_all:
        value = config.read_config(config_file)
        text = config.render_agents(root / "setup", target, config.active_instructions(enabled, value))
        if config.apply_agents(config_dir, text, backups, stamp):
            _progress("AGENTS.md: updated")
    catalog.save_manifest(paths.data_dir(), manifest)
    for note in packages.migrate(): _progress(note)
    try:
        _run_hooks(enabled, target)
    except packages.PackageError:
        # Fresh is destructive: put the user's config and AGENTS.md back from the pre-merge copy.
        if fresh:
            restored = _restore_merged(config_file, config_dir / "AGENTS.md", backups / stamp)
            if restored: _progress(f"install: restored {', '.join(restored)}")
        raise
    if backup is not None: _progress(f"fresh backup: {backup}")

def _install_or_update(args, target, update):
    if update: paths.pull_clone()
    root = paths.repo_root()
    requirements = catalog.load_requirements(root)
    lock = catalog.load_lock(root)
    packages.resolve(root, requirements, lock, refresh=update, skills=update and getattr(args, "all", False))
    env.ensure_template(root)
    env.apply(env.parse(), {name for package in requirements for name in package.get("env", [])})
    _sync(root, requirements, lock, target, fresh=getattr(args, "fresh", False), update_mode=update,
          update_all=getattr(args, "all", False))

def _on_path(path):
    target = os.path.normcase(os.path.normpath(str(path)))
    return any(os.path.normcase(os.path.normpath(part)) == target
               for part in os.environ.get("PATH", "").split(os.pathsep) if part)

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
    if not _on_path(paths.bin_dir()):
        failures.append("PATH")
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
        leftovers = packages.leftovers(manifest["installed"][ident])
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

def _origin(path):
    try:
        result = subprocess.run(["git", "-C", str(path), "remote", "get-url", "origin"],
                                capture_output=True, text=True)
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""

def _workkit_clone(path):
    url = _origin(path).rstrip("/").removesuffix(".git").lower()
    return (url.endswith("github.com/xenongee/opencode-xg-workkit")
            or url.endswith("github.com:xenongee/opencode-xg-workkit"))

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
    clone, clone_path = paths.cache_root(), ""
    if clone.exists() and clone.resolve() != dev_root.resolve():
        if not _workkit_clone(clone):
            print(f"workkit uninstall: {clone} is not a Workkit clone; keeping it", file=sys.stderr)
        elif not args.force and _dirty(clone):
            print("workkit uninstall: blocked; the Workkit clone has uncommitted or unpushed changes (use --force)", file=sys.stderr)
            return 1
        else:
            clone_path = str(clone)
            if os.name != "nt" or paths.sandboxed():
                shutil.rmtree(clone, ignore_errors=True); clone_path = ""
    (paths.data_dir() / "workkit-manifest.json").unlink(missing_ok=True)
    backups = paths.data_dir() / "workkit-backups"
    if backups.is_dir():
        for item in backups.iterdir():
            if item.name != "first": paths.remove_path(item)
    env.cleanup()
    _uninstall_cli(clone_path)
    print("workkit uninstall: removed the Workkit manifest, update backups, OS environment entries and CLI; "
          "kept workkit-backups/first; OpenCode is untouched.")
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
            command.add_argument("--force", action="store_true", help="skip the clone cleanliness check")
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
