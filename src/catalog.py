"""Read and validate requirements.json, requirements-lock.json and the manifest."""

import json
import re
from pathlib import Path

from workkit import paths

KINDS = {"npm-plugin", "local-plugin", "release", "uv-mcp", "local-mcp", "remote-mcp", "npm-cli", "skill"}
_ID = re.compile(r"[a-z0-9][a-z0-9_-]*\Z")
_NAME = re.compile(r"[a-z][a-z0-9_-]*\Z")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_REQUIRED = {
    "npm-plugin": ("package",), "local-plugin": (), "release": ("repo", "asset", "bin"),
    "uv-mcp": ("package", "bin"), "local-mcp": ("source", "script", "deps"),
    "remote-mcp": ("mcp",), "npm-cli": ("package", "bin"), "skill": ("repo", "path")}

class CatalogError(ValueError):
    pass

def _object(value, label):
    if not isinstance(value, dict):
        raise CatalogError(f"{label} must be an object")
    return value

def _text(value, label):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise CatalogError(f"{label} must be a non-empty trimmed string")
    return value

def _strings(value, label, *, empty=False):
    if (not isinstance(value, list) or (not value and not empty)
            or not all(isinstance(item, str) and item for item in value)):
        raise CatalogError(f"{label} must be a list of non-empty strings")
    return value

def _mcp(value, label):
    value = _object(value, label)
    if not _NAME.fullmatch(_text(value.get("name"), f"{label} name")):
        raise CatalogError(f"{label} has an invalid name")
    if "args" in value:
        _strings(value["args"], f"{label} args", empty=True)
    if "entry" in value:
        _text(value["entry"], f"{label} entry")
    if "url" in value and not _text(value["url"], f"{label} url").startswith("https://"):
        raise CatalogError(f"{label} url must use HTTPS")
    if "headers" in value and (not isinstance(value["headers"], dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in value["headers"].items())):
        raise CatalogError(f"{label} headers must map strings to strings")
    for flag in ("oauth", "disabled"):
        if flag in value and not isinstance(value[flag], bool):
            raise CatalogError(f"{label} {flag} must be a boolean")
    return value

def _filename(value, label):
    text = _text(value, label)
    if "/" in text or "\\" in text or ".." in text or text in (".",):
        raise CatalogError(f"{label} must be a single safe file name")
    return text

def _relative(value, label):
    text = _text(value, label)
    if ("\\" in text or ":" in text or text.startswith("/")
            or any(part in ("", ".", "..") for part in text.split("/"))):
        raise CatalogError(f"{label} must be a safe relative path")
    return text

def _post_install(value, label):
    if not isinstance(value, list):
        raise CatalogError(f"{label} must be a list")
    for step in value:
        step = _object(step, f"{label} step")
        if "run" not in step or set(step) - {"run", "timeout_secs", "allow_failure", "creates"}:
            raise CatalogError(f"{label} step must define run and optional timeout_secs/allow_failure/creates")
        run = step["run"]
        if isinstance(run, str):
            _text(run, f"{label} run")
        elif isinstance(run, dict):
            if set(run) != {"windows", "linux"}:
                raise CatalogError(f"{label} run must define windows and linux")
            for command in run.values():
                _text(command, f"{label} run")
        else:
            raise CatalogError(f"{label} run must be a string or a platform map")
        if "creates" in step:
            creates = step["creates"]
            if not isinstance(creates, list) or not all(isinstance(item, str) and item for item in creates):
                raise CatalogError(f"{label} creates must be a list of relative paths")
            for relative in creates:
                _relative(relative, f"{label} creates")
        if "timeout_secs" in step and (type(step["timeout_secs"]) is not int or step["timeout_secs"] <= 0):
            raise CatalogError(f"{label} timeout_secs must be a positive integer")
        if "allow_failure" in step and not isinstance(step["allow_failure"], bool):
            raise CatalogError(f"{label} allow_failure must be a boolean")

def _validate(package):
    package = _object(package, "package")
    ident = _text(package.get("id"), "package id")
    if not _ID.fullmatch(ident):
        raise CatalogError(f"invalid package id: {ident!r}")
    kind = package.get("kind")
    if kind not in KINDS:
        raise CatalogError(f"{ident} has an invalid kind")
    for field in _REQUIRED[kind]:
        if field not in package: raise CatalogError(f"{ident} requires {field}")
    if "package" in package:
        _text(package["package"], f"{ident} package")
    for field in ("bin", "script", "local_skill"):
        if field in package:
            _filename(package[field], f"{ident} {field}")
    if "preserve" in package:
        _strings(package["preserve"], f"{ident} preserve", empty=True)
    if kind in ("release", "skill"):
        if not _REPO.fullmatch(_text(package["repo"], f"{ident} repo")):
            raise CatalogError(f"{ident} repo must be owner/name")
    if kind == "release":
        asset = _object(package["asset"], f"{ident} asset")
        if set(asset) != {"linux", "windows"}:
            raise CatalogError(f"{ident} asset must define linux and windows")
        for value in (*asset.values(), *_object(package.get("archive_bin", {}), f"{ident} archive_bin").values()):
            _text(value, f"{ident} asset")
    if kind == "local-mcp":
        _text(package["source"], f"{ident} source")
        _text(package["script"], f"{ident} script")
        _strings(package["deps"], f"{ident} deps")
    if kind == "skill":
        skill_path = _text(package["path"], f"{ident} path")
        if skill_path.startswith(("/", "\\")) or ".." in skill_path.split("/"):
            raise CatalogError(f"{ident} path must stay inside the repository")
    if "mcp" in package:
        _mcp(package["mcp"], f"{ident} mcp")
        if kind == "remote-mcp" and "url" not in package["mcp"]: raise CatalogError(f"{ident} remote MCP requires a url")
    if "env" in package:
        _strings(package["env"], f"{ident} env")
    if "instructions" in package:
        _text(package["instructions"], f"{ident} instructions")
    if "post_install" in package:
        _post_install(package["post_install"], f"{ident} post_install")
    if "enabled" in package and not isinstance(package["enabled"], bool):
        raise CatalogError(f"{ident} enabled must be a boolean")
    package.setdefault("enabled", True)
    return package

def _read(path, label):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CatalogError(f"{label} is missing: {path}") from None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc: raise CatalogError(f"cannot read {label}: {exc}") from None
    return _object(data, label)

def load_requirements(root):
    data = _read(Path(root) / "requirements.json", "requirements.json")
    packages = data.get("packages")
    if not isinstance(packages, list) or not packages:
        raise CatalogError("requirements.json must contain a non-empty packages list")
    seen, result = set(), []
    for item in packages:
        package = _validate(item)
        if package["id"] in seen: raise CatalogError(f"duplicate package id: {package['id']}")
        seen.add(package["id"])
        result.append(package)
    return result

def enabled(packages):
    return [package for package in packages if package["enabled"]]

def external(package):
    return package["kind"] in ("npm-plugin", "local-plugin", "release", "uv-mcp", "npm-cli", "skill")

def _lock_paths(root):
    repo = Path(root) / "requirements-lock.json"
    dev = Path(__file__).resolve().parents[1]
    managed = Path(root).resolve() == paths.cache_root().resolve()
    if managed or (paths.sandboxed() and Path(root).resolve() == dev.resolve()):
        return paths.data_dir() / "requirements-lock.json", repo
    return repo, None

def load_lock(root):
    primary, fallback = _lock_paths(root)
    path = primary if primary.exists() else fallback
    if path is None or not path.exists():
        return {}
    data = _read(path, "requirements-lock.json")
    for section in ("npm", "pypi", "releases", "skills"):
        if section in data and not isinstance(data[section], dict): raise CatalogError(f"requirements-lock.json {section} must be an object")
    return data

def save_lock(root, lock):
    path, _ = _lock_paths(root)
    text = json.dumps(lock, indent=2, ensure_ascii=False) + "\n"
    paths.atomic_write(path, text.encode("utf-8"), 0o644)

_VERSIONS = {
    "npm-plugin": ("npm", "version"), "npm-cli": ("npm", "version"),
    "local-plugin": ("npm", "sdk_version"), "uv-mcp": ("pypi", "version"),
    "release": ("releases", "tag"), "skill": ("skills", "commit"),
}

def version_of(package, lock):
    section, field = _VERSIONS.get(package["kind"], (None, None))
    return lock.get(section, {}).get(package["id"], {}).get(field) if section else None

def load_manifest(directory):
    path = Path(directory) / "workkit-manifest.json"
    if not path.exists(): return {"installed": {}, "env_disabled": [], "catalog_disabled": []}
    data = _read(path, "workkit-manifest.json")
    installed, env_disabled = data.get("installed", {}), data.get("env_disabled", [])
    catalog_disabled = data.get("catalog_disabled", [])
    if not isinstance(installed, dict) or not all(isinstance(i, dict) for i in installed.values()):
        raise CatalogError("workkit-manifest.json installed must map ids to objects")
    if not isinstance(env_disabled, list) or not all(isinstance(i, str) for i in env_disabled):
        raise CatalogError("workkit-manifest.json env_disabled must be a list of names")
    if not isinstance(catalog_disabled, list) or not all(isinstance(i, str) for i in catalog_disabled):
        raise CatalogError("workkit-manifest.json catalog_disabled must be a list of names")
    return {"installed": installed, "env_disabled": env_disabled, "catalog_disabled": catalog_disabled}

def save_manifest(directory, manifest):
    text = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
    paths.atomic_write(Path(directory) / "workkit-manifest.json", text.encode("utf-8"), 0o600)
