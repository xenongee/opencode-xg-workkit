"""Careful JSONC edits for opencode.json(c), legacy cleanup and AGENTS.md."""

import json
import re
import sys
from pathlib import Path

import jsonc_document as jsonc

from workkit import paths

class ConfigError(ValueError):
    pass

def _parse(source):
    try:
        tokens = [token for token in jsonc.tokenize(source=source)
                  if token.kind not in (jsonc.TokenKind.WHITESPACE, jsonc.TokenKind.COMMENT)]
        chars = list(source)
        for index in range(1, len(tokens) - 1):
            previous, token, following = tokens[index - 1:index + 2]
            ends_value = (previous.kind in (jsonc.TokenKind.STRING, jsonc.TokenKind.NUMBER,
                                            jsonc.TokenKind.LITERAL) or previous.text in ("}", "]"))
            if token.text == "," and following.text in ("}", "]") and ends_value:
                chars[token.start] = " "
        document = jsonc.parse(source="".join(chars))
        if not isinstance(document.value, dict):
            raise ConfigError("config root must be an object")
        return document
    except (jsonc.JSONCDecodeError, RecursionError, UnicodeError):
        raise ConfigError("invalid or ambiguous JSONC") from None

def _find(root, path):
    node = root
    for index, part in enumerate(path):
        if not isinstance(node.value, dict):
            return node, index
        for key, child in zip(node.keys, node.children):
            if key.value == part:
                node = child
                break
        else:
            return node, index
    return node, len(path)

def _encode(value):
    try:
        return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise ConfigError("value is not unambiguous JSON") from None

def _comment_free(source, start, end):
    if any(token.kind == jsonc.TokenKind.COMMENT for token in jsonc.tokenize(source=source[start:end])):
        raise ConfigError("a managed value contains a comment; resolve it manually")
def _end(source, parent):
    """Return the insertion point after the last child, adding its missing comma."""
    end = parent.end - 1
    trailing = parent.children and any(
        token.text == "," and token.kind == jsonc.TokenKind.PUNCTUATION
        for token in jsonc.tokenize(source=source[parent.children[-1].end:end]))
    if parent.children and not trailing:
        position = parent.children[-1].end
        source = source[:position] + "," + source[position:]
        end += 1
    newline = "\r\n" if "\r\n" in source else "\n"
    line_start = source.rfind("\n", 0, end) + 1
    prefix = source[line_start:end]
    return source, end, newline, prefix if not prefix.strip() else ""

def _insert(source, parent, key, value):
    source, end, newline, indent = _end(source, parent)
    text = json.dumps(key) + ": " + value
    return source[:end] + newline + indent + "  " + text + newline + indent + source[end:]

def _append_array(source, parent, values):
    source, end, newline, indent = _end(source, parent)
    text = ("," + newline + indent + "  ").join(values)
    return source[:end] + newline + indent + "  " + text + newline + indent + source[end:]

def _separator(source, start, end):
    for token in jsonc.tokenize(source=source[start:end]):
        if token.kind == jsonc.TokenKind.PUNCTUATION and token.text == ",":
            return start + token.start
    raise ConfigError("invalid JSONC member separator")

def _trailing_comma(source, start, limit):
    for token in jsonc.tokenize(source=source[start:limit]):
        if token.kind == jsonc.TokenKind.PUNCTUATION:
            return start + token.start if token.text == "," else None
        if token.kind != jsonc.TokenKind.COMMENT and token.text.strip():
            return None
    return None

def _drop_spans(source, spans):
    for start, end in sorted(spans, reverse=True):
        source = source[:start] + source[end:]
    return source

def _drop_nodes(source, nodes, drop, limit):
    """Remove object members or array items plus one separator per contiguous run."""
    spans, index = [], 0
    while index < len(nodes):
        if index not in drop:
            index += 1
            continue
        last = index
        while last + 1 < len(nodes) and last + 1 in drop:
            last += 1
        start, end = nodes[index][0], nodes[last][1]
        if last + 1 < len(nodes):
            comma = _separator(source, end, nodes[last + 1][0])
        elif index > 0:
            comma = _separator(source, nodes[index - 1][1], start)
        else:
            comma = _trailing_comma(source, end, limit)
        _comment_free(source, start, end)
        spans.append((start, end))
        if comma is not None:
            spans.append((comma, comma + 1))
        index = last + 1
    return _drop_spans(source, spans)

def _delete_member(source, parent, name):
    index = next((i for i, key in enumerate(parent.keys) if key.value == name), None)
    if index is None: return source
    return _drop_nodes(source, [(key.start, child.end) for key, child in zip(parent.keys, parent.children)], {index}, parent.end)

def _remove_array_items(source, array, drop):
    return _drop_nodes(source, [(node.start, node.end) for node in array.children], drop, array.end)

def _replace(source, node, value):
    _comment_free(source, node.start, node.end)
    return source[:node.start] + _encode(value) + source[node.end:]

def _set(source, path, value):
    node, found = _find(_parse(source).root, path)
    if found == len(path):
        return _replace(source, node, value)
    if not isinstance(node.value, dict):
        raise ConfigError("a config path crosses a non-object value")
    encoded = _encode(value)
    for part in reversed(path[found + 1:]):
        encoded = "{" + json.dumps(part) + ":" + encoded + "}"
    return _insert(source, node, path[found], encoded)

def _remove(source, path):
    parent, found = _find(_parse(source).root, path[:-1])
    if found != len(path) - 1 or not isinstance(parent.value, dict):
        return source
    return _delete_member(source, parent, path[-1])

def _object_field(node, name):
    for key, child in zip(node.keys, node.children):
        if key.value == name: return child
    return None

def plugin_name(value):
    if isinstance(value, dict):
        value = value.get("package")
    if (not isinstance(value, str) or not value or "\\" in value or re.match(r"^[A-Za-z]:", value)
            or value.startswith(("-", "./", "../", "/", "file://"))):
        return None
    if value.startswith("@"):
        scope, _, rest = value[1:].partition("/")
        return f"@{scope}/{rest.partition('@')[0]}" if scope and rest else None
    return value.partition("@")[0] or None

def _sync_plugins(source, desired, remove, legacy=False):
    plugins, found = _find(_parse(source).root, ("plugins",))
    if found != 1:
        if not desired:
            return source
        values = [_encode(value) for value in desired.values()]
        return _insert(source, _parse(source).root, "plugins", "[" + ",".join(values) + "]")
    if not isinstance(plugins.value, list):
        raise ConfigError("plugins must be an array")
    drop = {index for index, node in enumerate(plugins.children)
            if plugin_name(node.value) in remove or (legacy and "opencode-workkit" in json.dumps(node.value))}
    if drop:
        source = _remove_array_items(source, plugins, drop)
    for name, reference in desired.items():
        plugins, found = _find(_parse(source).root, ("plugins",))
        if found != 1:
            source = _insert(source, _parse(source).root, "plugins", "[" + _encode(reference) + "]")
            continue
        for node in plugins.children:
            if plugin_name(node.value) != name:
                continue
            package = _object_field(node, "package") if isinstance(node.value, dict) else None
            if isinstance(node.value, dict) and package is None:
                raise ConfigError("plugin object has no package")
            source = _replace(source, package or node, reference)
            break
        else:
            plugins, _ = _find(_parse(source).root, ("plugins",))
            source = _append_array(source, plugins, [_encode(reference)])
    return source

def find_config(directory):
    directory = Path(directory)
    jsonc_path, json_path = directory / "opencode.jsonc", directory / "opencode.json"
    if jsonc_path.exists() and json_path.exists():
        print("workkit: both opencode.json and opencode.jsonc exist; editing opencode.jsonc",
              file=sys.stderr, flush=True)
        return jsonc_path
    return jsonc_path if jsonc_path.exists() else json_path

def read_config(path):
    path = Path(path)
    if not path.exists():
        return {}
    try:
        return _parse(path.read_text(encoding="utf-8")).value
    except (OSError, UnicodeError, ConfigError): raise ConfigError(f"cannot read {path.name}") from None

def update_config(path, *, plugins=None, servers=None, remove_plugins=(), remove_servers=(),
                  disable=(), enable=(), legacy=False):
    """Merge Workkit entries, optionally dropping old opencode-workkit records in one pass."""
    path = Path(path)
    source = path.read_text(encoding="utf-8") if path.exists() else "{}"
    original = source
    _parse(source)
    remove_servers = set(remove_servers)
    if legacy:
        node, found = _find(_parse(source).root, ("mcp", "servers"))
        if found == 2 and isinstance(node.value, dict):
            remove_servers |= {key.value for key, child in zip(node.keys, node.children)
                               if "opencode-workkit" in json.dumps(child.value)}
    for name in remove_servers: source = _remove(source, ("mcp", "servers", name))
    for name, desired in (servers or {}).items():
        node, found = _find(_parse(source).root, ("mcp", "servers", name))
        if found != 3:
            source = _set(source, ("mcp", "servers", name), desired)
            if name in disable:
                source = _set(source, ("mcp", "servers", name, "disabled"), True)
            continue
        for field, value in desired.items():
            if field != "disabled":
                source = _set(source, ("mcp", "servers", name, field), value)
        if name in disable: source = _set(source, ("mcp", "servers", name, "disabled"), True)
        elif name in enable: source = _remove(source, ("mcp", "servers", name, "disabled"))
    if plugins is not None or remove_plugins or legacy:
        source = _sync_plugins(source, plugins or {}, set(remove_plugins), legacy)
    if source == original:
        return False
    paths.atomic_write(path, source.encode("utf-8"), 0o600)
    return True

def active_instructions(packages, value):
    """Instruction sections only for enabled packages whose MCP is not disabled."""
    servers = (value.get("mcp") or {}).get("servers") or {}
    result = []
    for package in packages:
        if not package["enabled"] or "instructions" not in package:
            continue
        name = (package.get("mcp") or {}).get("name")
        if name and (servers.get(name) or {}).get("disabled"):
            continue
        result.append(package["instructions"])
    return result

def render_agents(setup_dir, target, instructions):
    setup = Path(setup_dir)
    layers = ["common.md", "windows.md" if target.platform == "windows" else "linux.md"]
    if target.platform == "wsl": layers.append("wsl.md")
    sources = [(name, setup / "instructions" / name) for name in layers]
    sources += [(f"components/{name}.md", setup / "instructions" / "components" / f"{name}.md") for name in instructions]
    sections = ["<!-- GENERATED by workkit; edit the referenced sources, not this file. -->"]
    for label, path in sources:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise ConfigError(f"cannot read instruction source: {label}") from None
        if not text:
            raise ConfigError(f"instruction source is empty: {label}")
        sections.append(f"<!-- Source: setup/instructions/{label} -->\n{text}")
    return "\n\n".join(sections) + "\n"

def apply_agents(config_dir, content, backups_dir, stamp):
    path = Path(config_dir) / "AGENTS.md"
    body = content.encode("utf-8")
    if path.is_file() and path.read_bytes() == body:
        return False
    paths.backup_file(path, backups_dir, stamp)
    paths.atomic_write(path, body, 0o600)
    return True
