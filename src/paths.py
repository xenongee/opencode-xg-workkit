"""Native OpenCode V2 paths, host detection and safe publication."""

import os
import platform
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

PlatformName = Literal["linux", "wsl", "windows"]
Architecture = Literal["x86_64", "arm64"]
REPOSITORY = "https://github.com/xenongee/opencode-xg-workkit.git"

@dataclass(frozen=True)
class Target:
    platform: PlatformName
    architecture: Architecture

def detect_platform() -> Target:
    system = platform.system().lower()
    if system == "linux": host = "wsl" if "microsoft" in platform.release().lower() else "linux"
    elif system == "windows": host = "windows"
    else: raise ValueError(f"unsupported operating system: {system!r}")
    machine = platform.machine().lower()
    architecture = {"x86_64": "x86_64", "amd64": "x86_64",
                    "aarch64": "arm64", "arm64": "arm64"}.get(machine)
    if architecture is None:
        raise ValueError(f"unsupported architecture: {machine!r}")
    return Target(host, architecture)

def _xdg(name: str, fallback: str) -> Path:
    value = os.environ.get(name)
    return Path(value) if value else Path.home() / fallback

def config_dir() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "opencode"

def data_dir() -> Path:
    return _xdg("XDG_DATA_HOME", ".local/share") / "opencode"

def bin_dir() -> Path:
    return Path.home() / ".local" / "bin"

def cache_root() -> Path:
    return _xdg("XDG_CACHE_HOME", ".cache") / "opencode-xg-workkit"

def sandboxed() -> bool:
    return os.environ.get("WORKKIT_SANDBOX") == "1"

def is_link(path: str | Path) -> bool:
    path = Path(path)
    return path.is_symlink() or path.is_junction()

def remove_path(path: str | Path) -> None:
    """Remove a path without following a symlink or NTFS junction."""
    path = Path(path)
    if path.is_junction():
        path.rmdir()
    elif path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path)

def sandbox(root: str | Path) -> Path:
    """Redirect every path Workkit writes to inside one throwaway directory."""
    root = Path(root).expanduser().resolve()
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    os.environ.update({
        "HOME": str(home), "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(root / "config"), "XDG_DATA_HOME": str(root / "data"),
        "XDG_CACHE_HOME": str(root / "cache"), "UV_TOOL_DIR": str(root / "uv-tools"),
        "UV_TOOL_BIN_DIR": str(home / ".local" / "bin"),
        "UV_CACHE_DIR": str(root / "cache" / "uv"),
        "npm_config_cache": str(root / "cache" / "npm"), "WORKKIT_SANDBOX": "1",
    })
    return root

def repo_root() -> Path:
    """The dev checkout, or the managed clone used by a plain tool install."""
    explicit = os.environ.get("WORKKIT_REPO_ROOT") if sandboxed() else None
    candidates = [Path(explicit).expanduser()] if explicit else [Path(__file__).resolve().parents[1]]
    for candidate in candidates:
        if (candidate / "requirements.json").is_file(): return candidate
    clone = cache_root()
    if not (clone / "requirements.json").is_file():
        clone.parent.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(["git", "clone", "--depth", "1", REPOSITORY, str(clone)],
                                capture_output=True, text=True)
        if result.returncode:
            raise OSError(f"git clone failed: {(result.stderr or result.stdout).strip()}")
    return clone

def pull_clone() -> None:
    """Update only the managed clone; a dev checkout is never asked to pull."""
    clone = cache_root()
    if repo_root().resolve() != clone.resolve():
        return
    subprocess.run(["git", "-C", str(clone), "checkout", "--", "requirements-lock.json"],
                   capture_output=True, text=True, check=False)
    result = subprocess.run(["git", "-C", str(clone), "pull", "--ff-only"], capture_output=True, text=True)
    if result.returncode:
        raise OSError(f"git pull failed: {(result.stderr or result.stdout).strip()}")

def atomic_write(path: str | Path, data: bytes, mode: int = 0o600) -> None:
    """publish bytes, rotating a locked Windows target to `<name>.old` once."""
    path = Path(path)
    if is_link(path):
        path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{os.getpid()}.tmp"
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
        try:
            os.replace(temporary, path)
        except PermissionError:
            if not path.exists():
                raise
            stale = path.parent / (path.name + ".old")
            stale.unlink(missing_ok=True)
            os.replace(path, stale)
            os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)

def prune_old(directory: str | Path) -> None:
    for path in Path(directory).glob("*.old"):
        try:
            path.unlink()
        except OSError:
            pass

def backup_file(path: str | Path, root: str | Path, stamp: str, keep: int = 10) -> Path | None:
    """Keep the first pre-Workkit copy forever and the latest `keep` update copies."""
    path = Path(path)
    if not path.is_file():
        return None
    root = Path(root)
    first = root / "first" / path.name
    if not first.exists():
        first.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(path, first)
    target = root / stamp / path.name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, target)
    snapshots = sorted(item for item in root.iterdir() if item.is_dir() and item.name != "first")
    for old in snapshots[:-keep]: shutil.rmtree(old, ignore_errors=True)
    return target
