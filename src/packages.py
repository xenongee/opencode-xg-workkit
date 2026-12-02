"""Resolve upstream versions, stage packages and publish them into the config."""

import functools
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from workkit import catalog, config, env, paths

_ARCHIVE_LIMIT = 768 * 1024 * 1024
_SKILL_URL = "https://raw.githubusercontent.com/"
_VERSION = re.compile(r"\d+(?:\.\d+)*\Z")

class PackageError(ValueError):
    pass

@functools.cache
def github_token():
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(name): return os.environ[name]
    if shutil.which("gh"):
        try:
            result = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True)
            return result.stdout.strip() or None
        except (OSError, subprocess.CalledProcessError):
            pass
    return None

def _download(url, limit=16 * 1024 * 1024):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https":
        raise PackageError(f"download refused: {url.split('?')[0]}")
    headers = {"User-Agent": "workkit", "Accept": "application/vnd.github+json"}
    if parsed.hostname == "api.github.com" and github_token():
        headers["Authorization"] = f"Bearer {github_token()}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=90) as response:
            body = response.read(limit + 1)
    except (OSError, ValueError) as exc:
        raise PackageError(f"download failed: {url.split('?')[0]} ({exc})") from None
    if len(body) > limit: raise PackageError(f"download exceeds its size limit: {url.split('?')[0]}")
    return body

def _json(url):
    try:
        return json.loads(_download(url))
    except (json.JSONDecodeError, UnicodeError):
        raise PackageError(f"malformed JSON from {url.split('?')[0]}") from None

def _npm_version(name):
    return _json(f"https://registry.npmjs.org/{urllib.parse.quote(name, safe='@')}/latest")["version"]

def _pypi_version(name, allow_prerelease):
    data = _json(f"https://pypi.org/pypi/{name}/json")
    if allow_prerelease: return data["info"]["version"]
    versions = [v for v, files in data["releases"].items()
                if _VERSION.fullmatch(v) and files and not all(f.get("yanked") for f in files)]
    try:
        return max(versions, key=lambda value: tuple(int(part) for part in value.split(".")))
    except (ValueError, TypeError):
        raise PackageError(f"no stable PyPI release for {name}") from None

def _resolve_release(package):
    data = _json(f"https://api.github.com/repos/{package['repo']}/releases/latest")
    tag = data.get("tag_name")
    if not isinstance(tag, str): raise PackageError(f"{package['id']}: malformed GitHub release")
    assets = {asset.get("name"): asset for asset in data.get("assets", [])}
    resolved = {"tag": tag, "assets": {}}
    for platform in ("linux", "windows"):
        for arch, arch_name, rust_arch in (("x86_64", "amd64", "x86_64"), ("arm64", "arm64", "aarch64")):
            name = _expand(package["asset"][platform], tag, arch_name, rust_arch)
            digest = (assets.get(name) or {}).get("digest") or ""
            if not digest.startswith("sha256:") or len(digest) != 71:
                raise PackageError(f"{package['id']}: {name} has no GitHub SHA-256 digest")
            resolved["assets"][f"{platform}-{arch}"] = {
                "url": f"https://github.com/{package['repo']}/releases/download/{tag}/{name}",
                "sha256": digest[7:].lower()}
    return resolved

def _resolve_skill(package, cache):
    repo = package["repo"]
    if repo not in cache:
        info = _json(f"https://api.github.com/repos/{repo}")
        commit = _json(f"https://api.github.com/repos/{repo}/commits/{info['default_branch']}")["sha"]
        tree = _json(f"https://api.github.com/repos/{repo}/git/trees/{commit}?recursive=1")
        if tree.get("truncated"): raise PackageError(f"{repo}: git tree is truncated")
        cache[repo] = (commit, tree["tree"])
    commit, entries = cache[repo]
    prefix = package["path"].strip("/") + "/"
    selected = []
    for entry in entries:
        if entry.get("type") != "blob" or entry.get("mode") == "120000": continue
        path = entry["path"]
        if path.startswith("/") or ".." in path.split("/"): raise PackageError(f"{repo}: unsafe tree path {path}")
        if path.startswith(prefix): selected.append((path[len(prefix):], path, int(entry.get("size", 0))))
    if not any(name.lower() in ("license", "license.txt", "license.md") for name, _, _ in selected):
        license_entry = next((e for e in entries if e.get("type") == "blob" and e.get("mode") != "120000"
                              and e["path"] in ("LICENSE", "LICENSE.txt", "LICENSE.md")), None)
        if license_entry:
            selected.append((license_entry["path"], license_entry["path"], int(license_entry.get("size", 0))))
    if not any(name == "SKILL.md" for name, _, _ in selected):
        raise PackageError(f"{package['id']}: SKILL.md is missing")
    if len(selected) > 32: raise PackageError(f"{package['id']}: more than 32 skill files")
    files = {}
    for relative, full, size in selected:
        if size > 512 * 1024: raise PackageError(f"{package['id']}: {relative} exceeds 512 KiB")
        url = f"{_SKILL_URL}{repo}/{commit}/{full}"
        files[relative] = {"url": url, "sha256": hashlib.sha256(_download(url, 512 * 1024)).hexdigest()}
    return {"repo": repo, "commit": commit, "files": files}

def resolve(root, packages, lock, *, refresh=False, skills=True):
    """Resolve enabled packages; skip only already-locked skills when skills=False."""
    for section in ("npm", "pypi", "releases", "skills"): lock.setdefault(section, {})
    changed, cache = False, {}
    for package in catalog.enabled(packages):
        ident, kind = package["id"], package["kind"]
        if not catalog.external(package): continue
        version = catalog.version_of(package, lock)
        if not refresh and version is not None: continue
        if kind == "skill" and not skills and version is not None: continue
        if kind in ("npm-plugin", "npm-cli"): lock["npm"][ident] = {"version": _npm_version(package["package"])}
        elif kind == "local-plugin": lock["npm"][ident] = {"sdk_version": _npm_version("@opencode/plugin")}
        elif kind == "uv-mcp":
            lock["pypi"][ident] = {"version": _pypi_version(package["package"], package.get("allow_prerelease", False))}
        elif kind == "release": lock["releases"][ident] = _resolve_release(package)
        elif kind == "skill": lock["skills"][ident] = _resolve_skill(package, cache)
        changed = True
    if changed: catalog.save_lock(root, lock)
    return lock

def _run(arguments, env=None, cwd=None, ignore=False):
    try:
        result = subprocess.run([str(a) for a in arguments], cwd=cwd, env=env, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", check=False)
    except OSError as exc:
        raise PackageError(f"cannot run {Path(str(arguments[0])).name}: {exc}") from None
    if result.returncode and not ignore:
        raise PackageError(f"{Path(str(arguments[0])).name} failed: "
                           + " | ".join((result.stderr or result.stdout or "").strip().splitlines()[-3:]))
    return result.stdout

def _npm():
    npm = shutil.which("npm")
    if not npm: raise PackageError("npm is unavailable")
    if os.name != "nt": return [npm]
    node, cli = shutil.which("node"), Path(npm).parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
    if not node or not cli.is_file(): raise PackageError("npm-cli.js is unavailable")
    return [node, str(cli)]

def _uv():
    uv = shutil.which("uv")
    if not uv: raise PackageError("uv is unavailable")
    return uv

def _tool_env():
    return dict(os.environ, UV_TOOL_DIR=str(paths.data_dir() / "uv-tools"), UV_TOOL_BIN_DIR=str(paths.bin_dir()))

def _platform(target):
    return "windows" if target.platform == "windows" else "linux"

def _expand(pattern, tag, arch, rust_arch):
    return (pattern.replace("{tag}", tag).replace("{version}", tag.removeprefix("v"))
            .replace("{arch}", arch).replace("{rust_arch}", rust_arch))

def _member(package, target, tag):
    arch = "amd64" if target.architecture == "x86_64" else "arm64"
    rust_arch = "x86_64" if target.architecture == "x86_64" else "aarch64"
    pattern = (package.get("archive_bin") or {}).get(_platform(target))
    return _expand(pattern, tag, arch, rust_arch) if pattern else package["bin"] + (".exe" if target.platform == "windows" else "")

def _extract(body, url, member):
    def read(stream):
        data = stream.read(_ARCHIVE_LIMIT + 1)
        if len(data) > _ARCHIVE_LIMIT:
            raise PackageError(f"{member} exceeds the extraction limit")
        return data
    try:
        if url.endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                matches = [i for i in archive.infolist()
                           if not i.is_dir() and i.filename.replace("\\", "/").rsplit("/", 1)[-1] == member]
                if len(matches) != 1: raise PackageError(f"release must contain exactly one {member}")
                info = matches[0]
                if stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG):
                    raise PackageError(f"{member} is not a regular file")
                if info.file_size > _ARCHIVE_LIMIT:
                    raise PackageError(f"{member} exceeds the extraction limit")
                with archive.open(info) as stream: return read(stream)
        if url.endswith((".tar.gz", ".tgz")):
            with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
                matches = [i for i in archive.getmembers()
                           if i.isfile() and i.name.rsplit("/", 1)[-1] == member]
                if len(matches) != 1: raise PackageError(f"release must contain exactly one {member}")
                if matches[0].size > _ARCHIVE_LIMIT:
                    raise PackageError(f"{member} exceeds the extraction limit")
                return read(archive.extractfile(matches[0]))
    except (KeyError, tarfile.TarError, zipfile.BadZipFile, OSError):
        raise PackageError(f"cannot extract {member} from the release archive") from None
    raise PackageError("unsupported release archive")

def _relative(name):
    if (not isinstance(name, str) or not name or name.startswith(("/", "\\")) or "\\" in name
            or ":" in name.split("/")[0] or ".." in name.split("/")):
        raise PackageError(f"unsafe skill path: {name!r}")
    return name

def _declared_creates(package, entry):
    declared = set(entry.get("creates") or [])
    declared.update(path for step in package.get("post_install", []) for path in step.get("creates", []))
    return declared


def _creates_present(package, entry):
    declared = _declared_creates(package, entry)
    created = _created_paths({"creates": list(declared)})
    return len(created) == len(declared) and all(path.exists() for _, path in created)


def present(package, entry):
    if not _creates_present(package, entry): return False
    kind = package["kind"]
    if kind in ("npm-plugin", "remote-mcp"): return True
    if kind == "local-plugin": return (paths.config_dir() / "plugins" / package["id"] / "package.json").is_file()
    if kind == "release": return (paths.bin_dir() / entry.get("bin", "")).is_file()
    if kind == "uv-mcp": return (paths.bin_dir() / entry.get("bin", "")).exists()
    if kind == "local-mcp": return (paths.data_dir() / entry.get("script", "")).is_file()
    if kind == "npm-cli":
        skill = entry.get("skill")
        return (not skill or (paths.config_dir() / "skills" / skill / "SKILL.md").is_file()) and \
               (paths.data_dir() / entry.get("npm", "") / "node_modules").is_dir() and \
               (paths.bin_dir() / entry.get("bin", "")).exists()
    if kind == "skill": return (paths.config_dir() / "skills" / entry.get("skill", "") / "SKILL.md").is_file()
    return False

def _note(message):
    print(f"workkit: {message}", file=sys.stderr, flush=True)

def _run_post_install(package, target):
    environment = dict(os.environ)
    parts = [part for part in environment.get("PATH", "").split(os.pathsep) if part]
    bindir = str(paths.bin_dir())
    if not any(os.path.normcase(os.path.normpath(part)) == os.path.normcase(os.path.normpath(bindir))
               for part in parts):
        environment["PATH"] = os.pathsep.join([bindir, *parts])
    for step in package.get("post_install", []):
        run = step["run"]
        if isinstance(run, dict):
            run = run["windows" if target.platform == "windows" else "linux"]
        # shortcut: TimeoutExpired kills the shell (cmd.exe/sh), not its grandchildren;
        # upgrade to a process group if a hook must cancel its whole tree.
        try:
            result = subprocess.run(run, shell=True, cwd=paths.data_dir(), env=environment,
                                    stdin=subprocess.DEVNULL, capture_output=True,
                                    text=True, encoding="utf-8", errors="replace",
                                    timeout=step.get("timeout_secs", 300))
        except (OSError, subprocess.TimeoutExpired) as exc:
            message = env.redact(str(exc))
            if step.get("allow_failure"):
                _note(f"{package['id']}: post_install failed (ignored): {message}")
                continue
            raise PackageError(f"{package['id']}: post_install failed: {message}") from None
        if result.returncode:
            output = env.redact((result.stderr or result.stdout or "").strip())[-2000:]
            if step.get("allow_failure"):
                _note(f"{package['id']}: post_install failed (ignored): {output}")
                continue
            raise PackageError(f"{package['id']}: post_install failed ({result.returncode}): {output}")

def post_install(package, target):
    paths.data_dir().mkdir(parents=True, exist_ok=True)
    _run_post_install(package, target)

def _created_paths(entry):
    root = paths.config_dir().resolve()
    result = []
    for relative in entry.get("creates") or []:
        if (not isinstance(relative, str) or "\\" in relative or ":" in relative or relative.startswith("/")
                or any(p in ("", ".", "..") for p in relative.split("/"))):
            continue
        path = paths.config_dir() / relative
        try:
            path.resolve().relative_to(root)
        except (ValueError, OSError):
            continue
        result.append((relative, path))
    return result

def leftovers(entry):
    """Declared hook results still present in the config directory."""
    return [relative for relative, path in _created_paths(entry) if path.exists()]

def _release(package, lock, target):
    data = lock["releases"][package["id"]]
    asset = data["assets"].get(f"{_platform(target)}-{target.architecture}")
    if asset is None: raise PackageError(f"{package['id']} has no asset for {target.platform}-{target.architecture}")
    prefix = f"https://github.com/{package['repo']}/releases/download/"
    if not asset["url"].startswith(prefix):
        raise PackageError(f"{package['id']}: untrusted release URL")
    body = _download(asset["url"], _ARCHIVE_LIMIT)
    if hashlib.sha256(body).hexdigest() != asset["sha256"]: raise PackageError(f"{package['id']}: archive SHA-256 mismatch")
    payload = _extract(body, asset["url"], _member(package, target, data["tag"]))
    name = package["bin"] + (".exe" if target.platform == "windows" else "")
    paths.atomic_write(paths.bin_dir() / name, payload, 0o755)
    return {"kind": "release", "version": data["tag"], "bin": name, "mcp": (package.get("mcp") or {}).get("name")}

def _uv_mcp(package, lock, target):
    version = lock["pypi"][package["id"]]["version"]
    extra = ["--prerelease=allow"] if re.search("[A-Za-z]", version) else []
    _run([_uv(), "tool", "install", "--force", *extra, f"{package['package']}=={version}"], _tool_env())
    name = package["bin"] + (".exe" if target.platform == "windows" else "")
    return {"kind": "uv-mcp", "version": version, "bin": name, "package": package["package"],
            "mcp": (package.get("mcp") or {}).get("name")}

def source_digest(package):
    """Hash a local package's own sources; CRLF and LF hash the same."""
    kind = package["kind"]
    if kind not in ("local-plugin", "local-mcp"): return None
    root, digest = paths.repo_root(), hashlib.sha256()
    if kind == "local-plugin":
        source = root / "setup" / "plugins" / package["id"]
        for item in sorted(source.rglob("*")):
            relative = item.relative_to(source)
            if not item.is_file() or item.is_symlink(): continue
            if relative.parts[0] in ("node_modules", "tests"): continue
            if item.suffix not in (".ts", ".js", ".mjs", ".cjs") and item.name != "package.json": continue
            digest.update(relative.as_posix().encode("utf-8") + b"\0")
            digest.update(item.read_bytes().replace(b"\r\n", b"\n") + b"\0")
        return digest.hexdigest()
    digest.update((root / package["source"]).read_bytes().replace(b"\r\n", b"\n") + b"\0")
    digest.update("\n".join(package["deps"]).encode("utf-8"))
    return digest.hexdigest()

def _local_mcp(package):
    paths.atomic_write(paths.data_dir() / "mcp" / package["script"],
                       (paths.repo_root() / package["source"]).read_bytes(), 0o600)
    arguments = [_uv(), "run", "--no-project", "--isolated"]
    for dependency in package["deps"]: arguments += ["--with", dependency]
    _run([*arguments, "--", "python", "-c", "import mcp"])
    return {"kind": "local-mcp", "script": f"mcp/{package['script']}", "mcp": package["mcp"]["name"],
            "digest": source_digest(package)}

def _copy_runtime(source, staging):
    for item in sorted(source.rglob("*")):
        if not item.is_file() or item.is_symlink(): continue
        relative = item.relative_to(source)
        if relative.parts[0] in ("node_modules", "tests"): continue
        if item.suffix not in (".ts", ".js", ".mjs", ".cjs") and item.name != "package.json": continue
        (staging / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, staging / relative)

def _local_plugin(package, lock):
    ident = package["id"]
    source, destination = paths.repo_root() / "setup" / "plugins" / ident, paths.config_dir() / "plugins" / ident
    staging = paths.data_dir() / "staging" / ident
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    _copy_runtime(source, staging)
    manifest = json.loads((staging / "package.json").read_text(encoding="utf-8"))
    manifest.setdefault("dependencies", {})["@opencode/plugin"] = lock["npm"][ident]["sdk_version"]
    (staging / "package.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    for name in package.get("preserve", []):
        chosen = destination / name if (destination / name).is_file() else source / name
        if chosen.is_file(): shutil.copy2(chosen, staging / name)
    _run([*_npm(), "install", "--omit=dev", "--package-lock=false", "--bin-links=false"], cwd=staging)
    return {"kind": "local-plugin", "version": lock["npm"][ident]["sdk_version"], "plugins": ident,
            "digest": source_digest(package)}

def _stage_local_skill(ident):
    source, staging = paths.repo_root() / "setup" / "skills" / ident, paths.data_dir() / "staging" / "skills" / ident
    shutil.rmtree(staging, ignore_errors=True)
    for item in sorted(source.rglob("*")):
        if item.is_file() and not item.is_symlink():
            paths.atomic_write(staging / item.relative_to(source), item.read_bytes(), 0o600)

def _npm_cli(package, lock, target):
    ident = package["id"]
    version = lock["npm"][ident]["version"]
    directory = paths.data_dir() / "npm" / ident
    directory.mkdir(parents=True, exist_ok=True)
    _run([*_npm(), "install", "--prefix", str(directory), "--no-save", f"{package['package']}@{version}"])
    entrypoint = directory / "node_modules" / ".bin" / package["bin"]
    if target.platform == "windows":
        name, content = package["bin"] + ".cmd", f'@echo off\r\ncall "{entrypoint}.cmd" %*\r\n'
    else:
        name, content = package["bin"], f'#!/bin/sh\nexec "{entrypoint}" "$@"\n'
    paths.atomic_write(paths.bin_dir() / name, content.encode("utf-8"), 0o755)
    entry = {"kind": "npm-cli", "version": version, "bin": name, "npm": f"npm/{ident}", "package": package["package"]}
    if package.get("mcp"): entry["mcp"] = package["mcp"]["name"]
    return entry

def _skill(package, lock):
    data = lock["skills"][package["id"]]
    staging = paths.data_dir() / "staging" / "skills" / package["id"]
    shutil.rmtree(staging, ignore_errors=True)
    for relative, item in data["files"].items():
        relative = _relative(relative)
        if not item.get("url", "").startswith(_SKILL_URL):
            raise PackageError(f"{package['id']}/{relative}: untrusted skill URL")
        body = _download(item["url"], 512 * 1024)
        if hashlib.sha256(body).hexdigest() != item["sha256"]:
            raise PackageError(f"{package['id']}/{relative}: SHA-256 mismatch")
        paths.atomic_write(staging / relative, body, 0o600)
    if not (staging / "SKILL.md").is_file(): raise PackageError(f"{package['id']}: SKILL.md is missing")
    return {"kind": "skill", "version": data["commit"], "skill": package["id"]}

def stage(package, lock, target, *, previous=None, refresh=False, fresh=False, refresh_skill=True):
    """Prepare a package outside the config directory; config files wait for publish()."""
    version = catalog.version_of(package, lock)
    if version is None and catalog.external(package):
        raise PackageError(f"{package['id']} has no requirements-lock.json entry")
    kind = package["kind"]
    digest = source_digest(package)
    if not refresh and not (fresh and kind in ("local-plugin", "skill")) and previous \
            and previous.get("version") == version and present(package, previous) \
            and (digest is None or previous.get("digest") == digest):
        if kind == "npm-cli" and package.get("local_skill") and refresh_skill:
            _stage_local_skill(package["local_skill"])
            previous["skill"] = package["local_skill"]
        return previous
    if kind == "npm-plugin": return {"kind": kind, "version": version, "plugin": package["package"]}
    if kind == "local-plugin": return _local_plugin(package, lock)
    if kind == "release": return _release(package, lock, target)
    if kind == "uv-mcp": return _uv_mcp(package, lock, target)
    if kind == "local-mcp": return _local_mcp(package)
    if kind == "remote-mcp": return {"kind": kind, "mcp": package["mcp"]["name"]}
    if kind == "npm-cli":
        entry = _npm_cli(package, lock, target)
        skill = package.get("local_skill")
        if skill:
            entry["skill"] = skill
            if refresh_skill or not (paths.config_dir() / "skills" / skill / "SKILL.md").is_file():
                _stage_local_skill(skill)
        return entry
    if kind == "skill": return _skill(package, lock)
    raise PackageError(f"{package['id']} has an unsupported kind")

def _swap(staging, destination):
    if not staging.is_dir(): return
    destination.parent.mkdir(parents=True, exist_ok=True)
    old = destination.with_name(destination.name + ".old")
    shutil.rmtree(old, ignore_errors=True)
    if destination.exists(): os.replace(destination, old)
    try:
        os.replace(staging, destination)
    except OSError:
        if old.exists() and not destination.exists(): os.replace(old, destination)
        raise
    shutil.rmtree(old, ignore_errors=True)

def publish(entry):
    """Move staged local plugins and skills into ~/.config/opencode."""
    kind = entry.get("kind")
    if kind == "local-plugin":
        _swap(paths.data_dir() / "staging" / entry["plugins"], paths.config_dir() / "plugins" / entry["plugins"])
    elif kind == "skill":
        _swap(paths.data_dir() / "staging" / "skills" / entry["skill"], paths.config_dir() / "skills" / entry["skill"])
    elif kind == "npm-cli" and entry.get("skill"):
        _swap(paths.data_dir() / "staging" / "skills" / entry["skill"], paths.config_dir() / "skills" / entry["skill"])

def remove(entry, target):
    kind = entry.get("kind")
    config_root = paths.config_dir().resolve()
    for _, path in _created_paths(entry):
        try:
            paths.remove_path(path)
            parent = path.parent
            while parent != config_root and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir(); parent = parent.parent
        except OSError:
            pass
    if kind in ("local-plugin", "skill"):
        field = "plugins" if kind == "local-plugin" else "skill"
        paths.remove_path(paths.config_dir() / ("plugins" if kind == "local-plugin" else "skills") / entry[field])
        paths.remove_path(paths.data_dir() / "staging" / (entry[field] if kind == "local-plugin" else f"skills/{entry[field]}"))
    elif kind == "release": (paths.bin_dir() / entry["bin"]).unlink(missing_ok=True)
    elif kind == "uv-mcp":
        if entry.get("package"): _run([_uv(), "tool", "uninstall", entry["package"]], _tool_env(), ignore=True)
        (paths.bin_dir() / entry["bin"]).unlink(missing_ok=True)
    elif kind == "local-mcp": (paths.data_dir() / entry["script"]).unlink(missing_ok=True)
    elif kind == "npm-cli":
        paths.remove_path(paths.data_dir() / entry["npm"])
        (paths.bin_dir() / entry["bin"]).unlink(missing_ok=True)
        if entry.get("skill"):
            paths.remove_path(paths.config_dir() / "skills" / entry["skill"])
            paths.remove_path(paths.data_dir() / "staging" / "skills" / entry["skill"])

def _legacy_root():
    if paths.sandboxed(): return paths.data_dir().parent / "opencode-workkit"
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "opencode-workkit"
    return Path.home() / ".local" / "share" / "opencode-workkit"

def migrate_providers(config_dir):
    """Move the old providers.json before local plugins are staged, so it is not overwritten."""
    source = _legacy_root() / "plugins" / "x-custom-providers" / "providers.json"
    target = Path(config_dir) / "plugins" / "x-custom-providers" / "providers.json"
    if source.is_file() and not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        return True
    return False

def migrate():
    """Clean old opencode-workkit references and remove the old folder."""
    notes = []
    config_path = config.find_config(paths.config_dir())
    if config_path.exists() and config.update_config(config_path, legacy=True):
        notes.append("config: removed old opencode-workkit references")
    for name in (".workkit-environment.lock", "workkit.env"):
        (paths.config_dir() / name).unlink(missing_ok=True)
    legacy = _legacy_root()
    if legacy.exists():
        source = legacy / "plugins" / "x-custom-providers" / "providers.json"
        target = paths.config_dir() / "plugins" / "x-custom-providers" / "providers.json"
        if source.is_file() and not target.is_file():
            notes.append(f"kept {legacy}: providers.json was not migrated")
        else:
            paths.remove_path(legacy)
            notes.append(f"removed {legacy}" if not legacy.exists() else
                         f"old folder partly locked: {legacy}; it will be cleaned on the next run after OpenCode restarts")
    return notes
