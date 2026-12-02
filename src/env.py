"""Read ~/.config/opencode/.env and publish its keys to the OS environment."""

import os
import re
import shlex
from pathlib import Path

from workkit import paths

_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_SECRET = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|COOKIE|CREDENTIAL", re.IGNORECASE)
_PUBLISH = re.compile(r"_(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|COOKIE|CREDENTIAL)\Z", re.IGNORECASE)
_RESERVED = {"PATH", "HOME", "USERPROFILE", "COMSPEC", "SYSTEMROOT", "WINDIR", "PATHEXT", "TEMP", "TMP",
             "SHELL", "USER", "USERNAME", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
             "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"}
_MARKER = "# >>> opencode-workkit env >>>"
_END = "# <<< opencode-workkit env <<<"
_DATA = "${XDG_DATA_HOME:-$HOME/.local/share}/opencode"
_SOURCE = f'[ -f "{_DATA}/env.sh" ] && . "{_DATA}/env.sh"'

class EnvironmentError(ValueError):
    pass

def dotenv_path() -> Path:
    return paths.config_dir() / ".env"

def ensure_template(repo: str | Path) -> Path:
    path = dotenv_path()
    if not path.exists():
        repo = Path(repo)
        secrets = repo / ".env"
        source = secrets if secrets.is_file() and _nonempty(secrets) else repo / ".env.example"
        content = source.read_bytes() if source.is_file() else b""
        paths.atomic_write(path, content, 0o600)
    return path

def _nonempty(path: Path) -> bool:
    try:
        return bool(parse(path))
    except EnvironmentError:
        return False

def parse(path: str | Path | None = None) -> dict[str, str]:
    path = Path(path) if path is not None else dotenv_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        raise EnvironmentError(f"cannot read {path.name}") from None
    if "\0" in text:
        raise EnvironmentError(f"{path.name} contains a NUL byte")
    values = {}
    for line in text.replace("\r\n", "\n").split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip()
        if not separator or not _KEY.fullmatch(key):
            continue
        if value and (value[0] in "\"'" or value[-1] in "\"'"):
            if len(value) < 2 or value[0] != value[-1] or value[0] not in "\"'": raise EnvironmentError(f"{path.name} has an unclosed quoted value")
            value = value[1:-1]
        if value:
            values[key] = value
    return values

def present(name: str, values: dict[str, str]) -> bool:
    return bool(values.get(name) or os.environ.get(name))

def redact(text: str, values: dict[str, str] | None = None) -> str:
    secrets = {value for value in (values or {}).values() if value}
    try:
        secrets.update(value for value in parse().values() if value)
    except EnvironmentError:
        pass
    for name, value in os.environ.items():
        if value and _SECRET.search(name):
            secrets.add(value)
    from workkit import packages

    token = packages.github_token()
    if token:
        secrets.add(token)
    for value in sorted(secrets, key=len, reverse=True):
        if len(value) >= 4:
            text = text.replace(value, "***")
    return text

def _publishable(values: dict[str, str], allowed=()) -> dict[str, str]:
    return {name: value for name, value in values.items()
            if value and name.upper() not in _RESERVED and (name in allowed or _PUBLISH.search(name))}

def apply(values: dict[str, str], allowed=()) -> tuple[str, ...]:
    """Publish only secret-like or package-requested keys; never PATH/HOME or a sandbox."""
    values = _publishable(values, allowed)
    if not values or paths.sandboxed(): return ()
    return _windows(values) if os.name == "nt" else _posix(values)

def _notify():
    import ctypes

    try:
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, ctypes.c_wchar_p("Environment"), 2, 1000, None)
    except (AttributeError, OSError):
        pass

def _windows(values):
    import winreg

    expand = getattr(winreg, "REG_EXPAND_SZ", winreg.REG_SZ)
    changed = []
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_SET_VALUE
    ) as key:
        for name, value in values.items():
            try:
                previous, kind = winreg.QueryValueEx(key, name)
            except FileNotFoundError: previous, kind = None, None
            if previous == value and kind in (winreg.REG_SZ, expand):
                continue
            kind = expand if (kind == expand or "%" in value) else winreg.REG_SZ
            winreg.SetValueEx(key, name, 0, kind, value); changed.append(name)
    if changed: _notify()
    return ("HKCU\\Environment",) if changed else ()

def cleanup(values=None):
    """Remove only the environment entries and profile blocks Workkit published."""
    try:
        values = _publishable(values if values is not None else parse())
    except EnvironmentError:
        values = _publishable(values or {})
    if os.name == "nt" and not paths.sandboxed():
        _windows_cleanup(values)
        return
    (paths.data_dir() / "env.sh").unlink(missing_ok=True)
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    (config_home / "environment.d" / "opencode-workkit.conf").unlink(missing_ok=True)
    for profile in (Path.home() / ".profile", Path.home() / ".bashrc"):
        if not profile.is_file(): continue
        text = profile.read_text(encoding="utf-8")
        stripped = _strip_block(text)
        if stripped != text: paths.atomic_write(profile, stripped.encode("utf-8"), 0o644)

def _windows_cleanup(values):
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                            winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
            for name in values:
                try: winreg.DeleteValue(key, name)
                except FileNotFoundError: pass
    except FileNotFoundError:
        return
    _notify()

def _strip_block(text):
    start = text.find(_MARKER)
    if start < 0: return text
    end = text.find(_END, start)
    if end < 0: return text
    end += len(_END)
    while end < len(text) and text[end] in "\r\n": end += 1
    while start > 0 and text[start - 1] in "\r\n": start -= 1
    return text[:start] + text[end:]

def _quote(value: str, systemd: bool) -> str:
    value = value.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + (value.replace("$", "$$") if systemd else value.replace("$", "\\$")) + '"'

def _posix(values):
    changed = []
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    environment_d = config_home / "environment.d" / "opencode-workkit.conf"
    lines = [f"{name}={_quote(value, True)}" for name, value in values.items()]
    paths.atomic_write(environment_d, ("\n".join(lines) + "\n").encode("utf-8"), 0o600)
    changed.append(str(environment_d))
    shell = paths.data_dir() / "env.sh"
    lines = ["# Generated by workkit; sourced from ~/.profile and ~/.bashrc.",
             *(f"export {name}={shlex.quote(value)}" for name, value in values.items())]
    paths.atomic_write(shell, ("\n".join(lines) + "\n").encode("utf-8"), 0o600)
    changed.append(str(shell))
    block = "\n".join((_MARKER, _SOURCE, _END)) + "\n"
    for profile in (Path.home() / ".profile", Path.home() / ".bashrc"):
        content = profile.read_text(encoding="utf-8") if profile.exists() else ""
        prefix = _strip_block(content).rstrip("\n")
        prefix = prefix + "\n\n" if prefix else ""
        paths.atomic_write(profile, (prefix + block).encode("utf-8"), 0o644)
        changed.append(str(profile))
    return tuple(changed)
