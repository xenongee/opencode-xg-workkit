import tests  # noqa: F401  (registers this checkout's src/ as the workkit package)
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from workkit import catalog, config, env, packages, paths

ROOT = Path(__file__).resolve().parents[1]


def parsed(path):
    return config._parse(Path(path).read_text(encoding="utf-8")).value


class EnvironmentTests(unittest.TestCase):
    def test_repo_dotenv_is_copied_when_config_env_is_missing(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            paths.sandbox(directory)
            repo = Path(directory) / "repo"
            repo.mkdir()
            (repo / ".env.example").write_text("EXA_API_KEY=\n", encoding="utf-8")
            (repo / ".env").write_text("EXA_API_KEY=secret-value\n", encoding="utf-8")
            env.ensure_template(repo)
            self.assertEqual(env.parse(paths.config_dir() / ".env"), {"EXA_API_KEY": "secret-value"})

    def test_posix_writer_publishes_environment_and_profile_hook(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            paths.sandbox(directory)
            changed = env._posix({"A": "x$y"})
            conf = Path(os.environ["XDG_CONFIG_HOME"]) / "environment.d" / "opencode-workkit.conf"
            self.assertIn('A="x$$y"', conf.read_text(encoding="utf-8"))
            self.assertIn("export A=", (paths.data_dir() / "env.sh").read_text(encoding="utf-8"))
            self.assertIn("env.sh", (Path.home() / ".profile").read_text(encoding="utf-8"))
            self.assertIn("XDG_DATA_HOME", (Path.home() / ".profile").read_text(encoding="utf-8"))
            self.assertEqual(len(changed), 4)

    def test_publishable_keeps_every_non_reserved_name(self):
        values = {"PATH": "x", "HOME": "y", "EXA_API_KEY": "z", "P4DA_BASE_URL": "u",
                  "GENIUS_TIMEOUT": "5", "GH_PAT": "p", "EMPTY": ""}
        self.assertEqual(env._publishable(values), {
            "EXA_API_KEY": "z", "P4DA_BASE_URL": "u", "GENIUS_TIMEOUT": "5", "GH_PAT": "p"})

    def test_windows_preserves_reg_expand_sz(self):
        import ctypes
        import sys

        class Key:
            def __enter__(self): return self
            def __exit__(self, *args): return False

        class Winreg:
            HKEY_CURRENT_USER, KEY_READ, KEY_SET_VALUE, REG_SZ, REG_EXPAND_SZ = object(), 1, 2, 1, 2

            def __init__(self): self.kind = None

            def CreateKeyEx(self, *args): return Key()

            def QueryValueEx(self, *args): return ("%USERPROFILE%\\bin", self.REG_EXPAND_SZ)

            def SetValueEx(self, key, name, reserved, kind, value): self.kind = kind

        fake = Winreg()
        with mock.patch.dict(sys.modules, {"winreg": fake}), \
             mock.patch.object(ctypes, "windll", mock.Mock(), create=True), \
             mock.patch("workkit.env._notify"):
            env._windows({"EXA_API_KEY": "new"})
        self.assertEqual(fake.kind, fake.REG_EXPAND_SZ)

    def test_windows_writer_uses_the_registry_once(self):
        import ctypes
        import sys

        class Key:
            def __enter__(self): return self
            def __exit__(self, *args): return False

        class Winreg:
            HKEY_CURRENT_USER, KEY_READ, KEY_SET_VALUE, REG_SZ = object(), 1, 2, 1

            def __init__(self): self.written = {}

            def CreateKeyEx(self, *args): return Key()

            def QueryValueEx(self, *args): raise FileNotFoundError

            def SetValueEx(self, key, name, reserved, kind, value): self.written[name] = value

        fake = Winreg()
        with mock.patch.dict(sys.modules, {"winreg": fake}), \
             mock.patch.object(ctypes, "windll", mock.Mock(), create=True):
            changed = env._windows({"KEY": "value"})
        self.assertEqual(changed, ("HKCU\\Environment",))
        self.assertEqual(fake.written, {"KEY": "value"})

    def test_empty_env_writes_no_system_targets_and_template_is_private(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            paths.sandbox(directory)
            repo = Path(directory) / "repo"
            repo.mkdir()
            (repo / ".env.example").write_text("EXA_API_KEY=\n# comment\n", encoding="utf-8")
            path = env.ensure_template(repo)
            self.assertEqual(path, paths.config_dir() / ".env")
            self.assertEqual(env.parse(path), {})
            self.assertEqual(env.apply({}), ())
            path.write_text("EXA_API_KEY='secret-value'\nP4DA_COOKIE=cookie-value\n", encoding="utf-8")
            values = env.parse(path)
            self.assertEqual(values["EXA_API_KEY"], "secret-value")
            self.assertEqual(env.apply(values), ())
            self.assertTrue(env.present("EXA_API_KEY", values))
            self.assertNotIn("secret-value", env.redact("EXA_API_KEY=secret-value", values))
            self.assertNotIn("cookie-value", env.redact("cookie-value", values))
            self.assertIn("***", env.redact("EXA_API_KEY=secret-value", values))

    def test_redact_uses_os_environment_even_when_dotenv_is_unreadable(self):
        secret = "0123456789abcdef" * 3
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.dict(os.environ, {"WORKKIT_TEST_TOKEN": secret}, clear=False):
            paths.sandbox(directory)
            self.assertNotIn(secret, env.redact(f"before {secret} after", {}))
            with mock.patch("workkit.env.parse", side_effect=env.EnvironmentError("unreadable")):
                self.assertNotIn(secret, env.redact(f"before {secret} after"))

    def test_unclosed_quote_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text('TOKEN="unclosed\n', encoding="utf-8")
            with self.assertRaises(env.EnvironmentError):
                env.parse(path)


class ConfigTests(unittest.TestCase):
    SOURCE = """{
  // keep this comment
  "model": "user/model",
  "providers": {"mine": {"baseURL": "https://example.invalid"}},
  "plugins": [
    {"package": "@dietrichgebert/ponytail@1.0.0", "options": {"keep": true}},
    "./local/other"
  ],
  "mcp": {"servers": {
    "exa": {"type": "remote", "url": "https://old.invalid", "headers": {"a": "b"},
            "oauth": false, "disabled": true, "timeout": 9000,
            "environment": {"KEEP": "1"}}
  }}
}"""

    def test_jsonc_merge_keeps_comments_options_and_user_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "opencode.jsonc"
            path.write_text(self.SOURCE, encoding="utf-8")
            changed = config.update_config(
                path,
                plugins={"@dietrichgebert/ponytail": "@dietrichgebert/ponytail@5.3.3"},
                servers={"exa": {
                    "type": "remote", "url": "https://new.invalid",
                    "headers": {"x": "y"}, "oauth": False,
                }},
                enable={"exa"},
            )
            self.assertTrue(changed)
            text = path.read_text(encoding="utf-8")
            self.assertIn("keep this comment", text)
            value = parsed(path)
            self.assertEqual(value["model"], "user/model")
            self.assertEqual(value["providers"], {"mine": {"baseURL": "https://example.invalid"}})
            self.assertEqual(value["plugins"][0]["package"], "@dietrichgebert/ponytail@5.3.3")
            self.assertEqual(value["plugins"][0]["options"], {"keep": True})
            self.assertEqual(value["plugins"][1], "./local/other")
            server = value["mcp"]["servers"]["exa"]
            self.assertNotIn("disabled", server)
            self.assertEqual(server["url"], "https://new.invalid")
            self.assertEqual(server["headers"], {"x": "y"})
            self.assertEqual(server["timeout"], 9000)
            self.assertEqual(server["environment"], {"KEEP": "1"})

    def test_new_server_starts_disabled_and_can_be_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "opencode.json"
            config.update_config(path, servers={"markitdown": {
                "type": "local", "command": ["markitdown-mcp"], "disabled": True,
            }}, plugins={"@dietrichgebert/ponytail": "@dietrichgebert/ponytail@5.3.3"})
            value = parsed(path)
            self.assertTrue(value["mcp"]["servers"]["markitdown"]["disabled"])
            self.assertEqual(value["plugins"], ["@dietrichgebert/ponytail@5.3.3"])
            config.update_config(
                path, servers={}, remove_servers={"markitdown"},
                remove_plugins={"@dietrichgebert/ponytail"},
            )
            value = parsed(path)
            self.assertNotIn("markitdown", value["mcp"]["servers"])
            self.assertEqual(value["plugins"], [])

    def test_plugin_name_ignores_windows_and_local_paths(self):
        self.assertIsNone(config.plugin_name(r"C:\old\opencode-workkit\npm\x"))
        self.assertIsNone(config.plugin_name("./plugins/x-workkit"))
        self.assertEqual(config.plugin_name("@dietrichgebert/ponytail@5.3.3"),
                         "@dietrichgebert/ponytail")

    def test_agents_skip_instructions_of_a_disabled_mcp(self):
        packages_list = catalog.load_requirements(ROOT)
        value = {"mcp": {"servers": {"markitdown": {"disabled": True}}}}
        names = config.active_instructions(packages_list, value)
        self.assertIn("cbm", names)
        self.assertNotIn("markitdown", names)
        value["mcp"]["servers"]["markitdown"]["disabled"] = False
        self.assertIn("markitdown", config.active_instructions(packages_list, value))
        text = config.render_agents(ROOT / "setup", paths.Target("linux", "x86_64"), ["taskmd"])
        self.assertIn("components/taskmd.md", text)
        self.assertNotIn("components/markitdown.md", text)
        self.assertIn("instructions/linux.md", text)


class ResolveTests(unittest.TestCase):
    def test_resolve_fills_only_missing_lock_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            requirements = {package["id"]: package for package in catalog.load_requirements(ROOT)}
            lock = {"npm": {"ponytail": {"version": "5.3.3"}}}
            with mock.patch.object(packages, "_npm_version", return_value="9.9.9"), \
                 mock.patch.object(packages, "_pypi_version", return_value="1.2.3"):
                packages.resolve(directory, [requirements["ponytail"], requirements["jscpd"]], lock)
            self.assertEqual(lock["npm"]["ponytail"], {"version": "5.3.3"})
            self.assertEqual(lock["npm"]["jscpd"], {"version": "9.9.9"})
            self.assertEqual(catalog.load_lock(directory)["npm"]["jscpd"]["version"], "9.9.9")

    def test_resolve_enabled_only_and_missing_skills_without_all(self):
        with tempfile.TemporaryDirectory() as directory:
            chosen = []
            def fake_skill(package, cache):
                chosen.append(package["id"])
                return {"commit": "new-" + package["id"],
                        "files": {"SKILL.md": {"url": "u", "sha256": "0" * 64}}}
            requirements = [
                {"id": "locked", "kind": "skill", "enabled": True, "repo": "a/b", "path": "skills/locked"},
                {"id": "new", "kind": "skill", "enabled": True, "repo": "a/b", "path": "skills/new"},
                {"id": "off", "kind": "skill", "enabled": False, "repo": "a/b", "path": "skills/off"},
            ]
            lock = {"skills": {"locked": {"commit": "old"}}}
            with mock.patch.object(packages, "_resolve_skill", side_effect=fake_skill):
                packages.resolve(directory, requirements, lock, refresh=True, skills=False)
            self.assertEqual(lock["skills"]["locked"]["commit"], "old")
            self.assertEqual(lock["skills"]["new"]["commit"], "new-new")
            self.assertNotIn("off", lock["skills"])
            self.assertEqual(chosen, ["new"])

    def test_pypi_version_ignores_yanked_empty_and_nonstandard(self):
        data = {"info": {"version": "9.9.9"}, "releases": {
            "1.2.0": [{"yanked": False}], "1.3.0": [{"yanked": True}],
            "2.0.0-rc1": [{"yanked": False}], "3.0.0": [], "1.2.1": [{"yanked": False}]}}
        with mock.patch.object(packages, "_json", return_value=data):
            self.assertEqual(packages._pypi_version("pkg", False), "1.2.1")

    def test_skill_resolution_rejects_bad_trees_and_skips_symlinks(self):
        def tree(entries, truncated=False):
            return lambda url: (
                {"default_branch": "main"} if url.endswith("/repos/a/b")
                else {"sha": "a" * 40} if "/commits/" in url
                else {"truncated": truncated, "tree": entries}
            )

        package = {"id": "x", "kind": "skill", "repo": "a/b", "path": "skills/x"}
        with mock.patch.object(packages, "_json", side_effect=tree([], truncated=True)):
            with self.assertRaises(packages.PackageError):
                packages._resolve_skill(package, {})
        entries = [
            {"path": "skills/x/SKILL.md", "type": "blob", "mode": "100644", "size": 3},
            {"path": "skills/x/link.md", "type": "blob", "mode": "120000", "size": 3},
            {"path": "skills/x/nested/a.md", "type": "blob", "mode": "100644", "size": 3},
        ]
        with mock.patch.object(packages, "_json", side_effect=tree(entries)), \
             mock.patch.object(packages, "_download", return_value=b"abc"):
            resolved = packages._resolve_skill(package, {})
        self.assertEqual(set(resolved["files"]), {"SKILL.md", "nested/a.md"})
        self.assertEqual(resolved["files"]["SKILL.md"]["sha256"], "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")


class InstallTests(unittest.TestCase):
    def test_local_plugin_stages_outside_plugins_and_preserves_providers(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            root = Path(directory)
            repo = root / "repo"
            plugin = repo / "setup" / "plugins" / "x-custom-providers"
            plugin.mkdir(parents=True)
            (repo / "requirements.json").write_text("{}", encoding="utf-8")
            (plugin / "index.ts").write_text("export default {}\n", encoding="utf-8")
            (plugin / "package.json").write_text(
                json.dumps({"name": "p", "dependencies": {"@opencode/plugin": "1.0.0"}}),
                encoding="utf-8",
            )
            (plugin / "README.md").write_text("docs", encoding="utf-8")
            (plugin / "providers.json").write_text('{"repo": true}', encoding="utf-8")
            (plugin / "tsconfig.json").write_text("{}", encoding="utf-8")
            (plugin / "tests").mkdir()
            (plugin / "tests" / "cost.test.ts").write_text("test", encoding="utf-8")
            os.environ["WORKKIT_REPO_ROOT"] = str(repo)
            paths.sandbox(root / "sandbox")
            destination = paths.config_dir() / "plugins" / "x-custom-providers"
            destination.mkdir(parents=True)
            (destination / "providers.json").write_text('{"user": true}', encoding="utf-8")
            package = {"id": "x-custom-providers", "kind": "local-plugin", "preserve": ["providers.json"]}
            lock = {"npm": {"x-custom-providers": {"sdk_version": "2.4.3"}}}
            target = paths.detect_platform()
            with mock.patch.object(packages, "_run") as run:
                entry = packages.stage(package, lock, target, fresh=False)
                run.assert_called_once()
                self.assertEqual(run.call_args.kwargs["cwd"], paths.data_dir() / "staging" / "x-custom-providers")
            self.assertFalse((destination / "index.ts").exists())
            packages.publish(entry)
            self.assertEqual(entry["version"], "2.4.3")
            self.assertTrue((destination / "index.ts").is_file())
            self.assertFalse((destination / "README.md").exists())
            self.assertFalse((destination / "tsconfig.json").exists())
            self.assertFalse((destination / "tests").exists())
            self.assertEqual((destination / "providers.json").read_text(), '{"user": true}')
            manifest = json.loads((destination / "package.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["dependencies"]["@opencode/plugin"], "2.4.3")
            with mock.patch.object(packages, "_run"):
                packages.publish(packages.stage(package, lock, target, fresh=True))
            self.assertEqual(
                (destination / "providers.json").read_text(encoding="utf-8"), '{"user": true}'
            )

    def test_local_sources_restage_only_when_their_digest_changes(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            root = Path(directory)
            repo = root / "repo"
            plugin = repo / "setup" / "plugins" / "x-custom-providers"
            (plugin / "tests").mkdir(parents=True)
            (plugin / "index.ts").write_bytes(b"export default {}\r\n")
            (plugin / "package.json").write_text(json.dumps({"name": "p"}), encoding="utf-8")
            (plugin / "tests" / "cost.test.ts").write_text("test", encoding="utf-8")
            script = repo / "setup" / "mcp" / "x-4pda" / "x-4pda.py"
            script.parent.mkdir(parents=True)
            script.write_bytes(b"print('ok')\n")
            (repo / "requirements.json").write_text("{}", encoding="utf-8")
            os.environ["WORKKIT_REPO_ROOT"] = str(repo)
            paths.sandbox(root / "sandbox")
            lock = {"npm": {"x-custom-providers": {"sdk_version": "2.4.3"}}}
            target = paths.detect_platform()
            source_package = {"id": "x-custom-providers", "kind": "local-plugin", "preserve": ["providers.json"]}
            plugin_entry = {"kind": "local-plugin", "version": "2.4.3", "plugins": "x-custom-providers",
                            "digest": packages.source_digest(source_package)}
            (plugin / "index.ts").write_bytes(b"export default {}\n")
            self.assertEqual(packages.source_digest(source_package), plugin_entry["digest"])
            destination = paths.config_dir() / "plugins" / "x-custom-providers"
            destination.mkdir(parents=True)
            (destination / "package.json").write_text("{}", encoding="utf-8")
            (destination / "providers.json").write_text('{"user": true}', encoding="utf-8")
            with mock.patch.object(packages, "_run") as run:
                self.assertIs(packages.stage(source_package, lock, target, previous=plugin_entry), plugin_entry)
                self.assertEqual(run.call_count, 0)
                (plugin / "index.ts").write_bytes(b"export default { changed: true }\n")
                rebuilt = packages.stage(source_package, lock, target, previous=plugin_entry)
                self.assertEqual(run.call_count, 1)
                self.assertNotEqual(rebuilt["digest"], plugin_entry["digest"])
                packages.publish(rebuilt)
            self.assertEqual((destination / "providers.json").read_text(), '{"user": true}')
            self.assertFalse((destination / "tests").exists())

            mcp_package = {"id": "x-4pda", "kind": "local-mcp", "source": "setup/mcp/x-4pda/x-4pda.py",
                           "script": "4pda.py", "deps": ["mcp>=1.6,<2", "httpx"],
                           "mcp": {"name": "x_forum_4pda"}}
            with mock.patch.object(packages, "_run"):
                mcp_entry = packages.stage(mcp_package, lock, target)
            with mock.patch.object(packages, "_run") as run:
                self.assertIs(packages.stage(mcp_package, lock, target, previous=mcp_entry), mcp_entry)
                self.assertEqual(run.call_count, 0)
                script.write_bytes(b"print('ok')\r\n")
                self.assertEqual(packages.source_digest(mcp_package), mcp_entry["digest"])
                script.write_bytes(b"print('changed')\n")
                rebuilt = packages.stage(mcp_package, lock, target, previous=mcp_entry)
                self.assertEqual(run.call_count, 1)
                self.assertNotEqual(rebuilt["digest"], mcp_entry["digest"])

    def test_fresh_stage_prefers_a_migrated_legacy_providers_json(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            root = Path(directory)
            repo = root / "repo"
            plugin = repo / "setup" / "plugins" / "x-custom-providers"
            plugin.mkdir(parents=True)
            (repo / "requirements.json").write_text("{}", encoding="utf-8")
            (plugin / "index.ts").write_text("export default {}\n", encoding="utf-8")
            (plugin / "package.json").write_text(
                json.dumps({"name": "p", "dependencies": {"@opencode/plugin": "1.0.0"}}), encoding="utf-8"
            )
            (plugin / "providers.json").write_text('{"repo": true}', encoding="utf-8")
            os.environ["WORKKIT_REPO_ROOT"] = str(repo)
            paths.sandbox(root / "sandbox")
            legacy = paths.data_dir().parent / "opencode-workkit" / "plugins" / "x-custom-providers"
            legacy.mkdir(parents=True)
            (legacy / "providers.json").write_text('{"legacy": true}', encoding="utf-8")
            self.assertTrue(packages.migrate_providers(paths.config_dir()))
            package = {"id": "x-custom-providers", "kind": "local-plugin", "preserve": ["providers.json"]}
            lock = {"npm": {"x-custom-providers": {"sdk_version": "2.4.3"}}}
            with mock.patch.object(packages, "_run"):
                packages.publish(packages.stage(package, lock, paths.detect_platform(), fresh=True))
            destination = paths.config_dir() / "plugins" / "x-custom-providers" / "providers.json"
            self.assertEqual(destination.read_text(encoding="utf-8"), '{"legacy": true}')
            packages.migrate()
            self.assertFalse((paths.data_dir().parent / "opencode-workkit").exists())

    def test_skill_stage_is_idempotent_and_validates_the_lock(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            paths.sandbox(directory)
            commit = "a" * 40
            url = f"https://raw.githubusercontent.com/a/b/{commit}/skills/x/SKILL.md"
            digest = hashlib.sha256(b"abc").hexdigest()
            package = {"id": "x", "kind": "skill"}
            lock = {"skills": {"x": {"commit": commit, "files": {"SKILL.md": {"url": url, "sha256": digest}}}}}
            with mock.patch.object(packages, "_download", return_value=b"abc") as download:
                entry = packages.stage(package, lock, paths.detect_platform())
                packages.publish(entry)
                self.assertEqual(entry["version"], commit)
                self.assertTrue((paths.config_dir() / "skills" / "x" / "SKILL.md").is_file())
                self.assertEqual(packages.stage(package, lock, paths.detect_platform(), previous=entry), entry)
                self.assertEqual(download.call_count, 1)
            for relative, target_url in (("../evil", url), ("SKILL.md", "https://evil.example/x")):
                bad = {"skills": {"x": {"commit": commit, "files": {relative: {
                    "url": target_url, "sha256": digest}}}}}
                with self.assertRaises(packages.PackageError):
                    packages.stage(package, bad, paths.detect_platform())

    def test_present_requires_the_local_skill(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            paths.sandbox(directory)
            name = "playwright-cli.cmd" if os.name == "nt" else "playwright-cli"
            package = {"id": "playwright-cli", "kind": "npm-cli", "bin": "playwright-cli"}
            entry = {"bin": name, "npm": "npm/playwright-cli", "skill": "x-playwright-cli"}
            (paths.bin_dir() / name).parent.mkdir(parents=True, exist_ok=True)
            (paths.bin_dir() / name).write_text("x", encoding="utf-8")
            (paths.data_dir() / "npm" / "playwright-cli" / "node_modules").mkdir(parents=True)
            self.assertFalse(packages.present(package, entry))
            skill = paths.config_dir() / "skills" / "x-playwright-cli" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("x", encoding="utf-8")
            self.assertTrue(packages.present(package, entry))

    def test_present_requires_declared_creates_for_every_kind(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            paths.sandbox(directory)
            package = {"id": "engram", "kind": "release",
                       "post_install": [{"run": "x", "creates": ["plugins/engram.ts"]}]}
            entry = {"bin": "engram", "mcp": "engram", "creates": ["plugins/engram.ts"]}
            (paths.bin_dir() / "engram").parent.mkdir(parents=True, exist_ok=True)
            (paths.bin_dir() / "engram").write_text("x", encoding="utf-8")
            self.assertFalse(packages.present(package, entry))
            plugin = paths.config_dir() / "plugins" / "engram.ts"
            plugin.parent.mkdir(parents=True)
            plugin.write_text("x", encoding="utf-8")
            self.assertTrue(packages.present(package, entry))
            plugin.unlink()
            entry.pop("creates")
            self.assertFalse(packages.present(package, entry))

    def test_post_install_platform_map_string_and_failure(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            paths.sandbox(directory)
            with mock.patch("workkit.packages.subprocess.run") as run:
                run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
                same = {"id": "x", "post_install": [{"run": "echo same"}]}
                packages.post_install(same, paths.Target("windows", "x86_64"))
                packages.post_install(same, paths.Target("linux", "x86_64"))
                self.assertEqual([call.args[0] for call in run.call_args_list], ["echo same", "echo same"])
                mapped = {"id": "x", "post_install": [{"run": {"windows": "win", "linux": "lin"}}]}
                packages.post_install(mapped, paths.Target("windows", "x86_64"))
                packages.post_install(mapped, paths.Target("linux", "x86_64"))
                packages.post_install(mapped, paths.Target("wsl", "x86_64"))
                self.assertEqual([call.args[0] for call in run.call_args_list[-3:]], ["win", "lin", "lin"])
                for call in run.call_args_list:
                    self.assertEqual(call.kwargs["cwd"], paths.data_dir())
                    self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
                    first = call.kwargs["env"]["PATH"].split(os.pathsep)[0]
                    self.assertEqual(os.path.normcase(os.path.normpath(first)),
                                     os.path.normcase(os.path.normpath(str(paths.bin_dir()))))
            failed = {"id": "x", "post_install": [{"run": "exit 7", "allow_failure": True}]}
            with mock.patch("workkit.packages.subprocess.run",
                            return_value=mock.Mock(returncode=7, stdout="", stderr="boom")):
                packages.post_install(failed, paths.Target("linux", "x86_64"))
            failed["post_install"][0]["allow_failure"] = False
            with mock.patch("workkit.packages.subprocess.run",
                            return_value=mock.Mock(returncode=7, stdout="", stderr="boom")):
                with self.assertRaises(packages.PackageError):
                    packages.post_install(failed, paths.Target("linux", "x86_64"))

    def test_post_install_timeout_and_oserror_respect_allow_failure(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            paths.sandbox(directory)
            package = {"id": "x", "post_install": [{"run": "x", "timeout_secs": 1, "allow_failure": True}]}
            with mock.patch("workkit.packages.subprocess.run",
                            side_effect=subprocess.TimeoutExpired("x", 1)):
                packages.post_install(package, paths.Target("linux", "x86_64"))
            with mock.patch("workkit.packages.subprocess.run", side_effect=OSError("no shell")):
                packages.post_install(package, paths.Target("linux", "x86_64"))
            package["post_install"][0]["allow_failure"] = False
            with mock.patch("workkit.packages.subprocess.run",
                            side_effect=subprocess.TimeoutExpired("x", 1)):
                with self.assertRaises(packages.PackageError):
                    packages.post_install(package, paths.Target("linux", "x86_64"))
            with mock.patch("workkit.packages.subprocess.run", side_effect=OSError("no shell")):
                with self.assertRaises(packages.PackageError):
                    packages.post_install(package, paths.Target("linux", "x86_64"))

    def test_post_install_runs_in_the_workkit_data_dir(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            paths.sandbox(directory)
            script = Path(directory) / "cwd.py"
            script.write_text(
                "import os, pathlib\n"
                "pathlib.Path(os.environ['WORKKIT_CWD_OUT']).write_text(os.getcwd(), encoding='utf-8')\n",
                encoding="utf-8",
            )
            os.environ["WORKKIT_CWD_OUT"] = str(Path(directory) / "cwd.txt")
            package = {"id": "x", "post_install": [{"run": f'"{sys.executable}" "{script}"'}]}
            packages.post_install(package, paths.detect_platform())
            actual = Path((Path(directory) / "cwd.txt").read_text(encoding="utf-8"))
            self.assertEqual(actual.resolve(), paths.data_dir().resolve())

    def test_post_install_redacts_before_truncating(self):
        secret = "0123456789abcdef" * 3
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.dict(os.environ, {"WORKKIT_TEST_TOKEN": secret}):
            paths.sandbox(directory)
            package = {"id": "x", "post_install": [{"run": "exit 7"}]}
            result = mock.Mock(returncode=7, stdout="", stderr="x" * 1980 + secret)
            with mock.patch("workkit.packages.subprocess.run", return_value=result):
                with self.assertRaises(packages.PackageError) as raised:
                    packages.post_install(package, paths.Target("linux", "x86_64"))
            self.assertNotIn(secret, str(raised.exception))
            self.assertIn("***", str(raised.exception))

    def test_remove_deletes_declared_creates_idempotently(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            paths.sandbox(directory)
            config_dir = paths.config_dir()
            plugin = config_dir / "plugins" / "engram.ts"
            plugin.parent.mkdir(parents=True)
            plugin.write_text("// engram\n", encoding="utf-8")
            outside = Path(directory) / "outside.txt"
            outside.write_text("keep", encoding="utf-8")
            entry = {"kind": "release", "bin": "engram",
                     "creates": ["plugins/engram.ts", "../outside.txt"]}
            packages.remove(entry, paths.detect_platform())
            self.assertFalse(plugin.exists())
            self.assertTrue(outside.is_file())
            packages.remove(entry, paths.detect_platform())

    def test_leftovers_reports_only_declared_present_files(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            paths.sandbox(directory)
            entry = {"creates": ["plugins/engram.ts", "../outside.txt"]}
            self.assertEqual(packages.leftovers(entry), [])
            plugin = paths.config_dir() / "plugins" / "engram.ts"
            plugin.parent.mkdir(parents=True)
            plugin.write_text("x", encoding="utf-8")
            self.assertEqual(packages.leftovers(entry), ["plugins/engram.ts"])

    def test_release_archives_require_the_exact_member(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("tool.exe", b"MZ")
        self.assertEqual(packages._extract(buffer.getvalue(), "x.zip", "tool.exe"), b"MZ")
        with self.assertRaises(packages.PackageError):
            packages._extract(buffer.getvalue(), "x.zip", "other.exe")

        tar_buffer = io.BytesIO()
        with tarfile.open(fileobj=tar_buffer, mode="w:gz") as archive:
            info = tarfile.TarInfo("bin/tool")
            info.size = 2
            archive.addfile(info, io.BytesIO(b"ok"))
        self.assertEqual(packages._extract(tar_buffer.getvalue(), "x.tar.gz", "tool"), b"ok")
        taskmd = {"id": "taskmd", "bin": "taskmd", "archive_bin": {
            "linux": "taskmd-linux-{arch}", "windows": "taskmd-windows-{arch}.exe",
        }}
        self.assertEqual(
            packages._member(taskmd, paths.Target("windows", "x86_64"), "v0.8.0"),
            "taskmd-windows-amd64.exe",
        )

    def test_release_url_must_be_the_github_release(self):
        package = {"id": "x", "kind": "release", "repo": "a/b",
                   "asset": {"linux": "x", "windows": "x"}, "bin": "x"}
        lock = {"releases": {"x": {"tag": "v1", "assets": {"linux-x86_64": {
            "url": "https://api.github.com.evil.com/x", "sha256": "0" * 64}}}}}
        with mock.patch.object(packages, "_download") as download:
            with self.assertRaises(packages.PackageError):
                packages._release(package, lock, paths.Target("linux", "x86_64"))
        download.assert_not_called()

    def test_archive_members_are_size_limited(self):
        zipped = io.BytesIO()
        with zipfile.ZipFile(zipped, "w") as archive:
            archive.writestr("tool.exe", b"0123456789")
        tarball = io.BytesIO()
        with tarfile.open(fileobj=tarball, mode="w:gz") as archive:
            info = tarfile.TarInfo("tool")
            info.size = 10
            archive.addfile(info, io.BytesIO(b"0123456789"))
        with mock.patch.object(packages, "_ARCHIVE_LIMIT", 4):
            for body, url, member in ((zipped.getvalue(), "x.zip", "tool.exe"),
                                      (tarball.getvalue(), "x.tar.gz", "tool")):
                with self.assertRaises(packages.PackageError):
                    packages._extract(body, url, member)

    def test_download_refuses_non_https(self):
        with self.assertRaises(packages.PackageError):
            packages._download("file:///etc/passwd")


class MigrationTests(unittest.TestCase):
    def test_old_folder_and_references_are_cleaned(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            paths.sandbox(directory)
            config_dir = paths.config_dir()
            config_dir.mkdir(parents=True)
            legacy = paths.data_dir().parent / "opencode-workkit"
            (legacy / "plugins" / "x-custom-providers").mkdir(parents=True)
            (legacy / "plugins" / "x-custom-providers" / "providers.json").write_text(
                '{"legacy": true}', encoding="utf-8"
            )
            (config_dir / "workkit.env").write_text("OLD=1", encoding="utf-8")
            (config_dir / "opencode.json").write_text(json.dumps({
                "plugins": [str(legacy / "npm" / "oh-my-opencode-slim")],
                "mcp": {"servers": {
                    "old": {"type": "local", "command": [str(legacy / "bin" / "engram.exe")]},
                    "mine": {"type": "local", "command": ["keep-me"]},
                }},
            }), encoding="utf-8")
            self.assertTrue(packages.migrate_providers(config_dir))
            notes = packages.migrate()
            self.assertTrue(any("removed" in note for note in notes))
            self.assertFalse(legacy.exists())
            value = parsed(config_dir / "opencode.json")
            self.assertEqual(value["plugins"], [])
            self.assertNotIn("old", value["mcp"]["servers"])
            self.assertIn("mine", value["mcp"]["servers"])
            self.assertEqual(
                (config_dir / "plugins" / "x-custom-providers" / "providers.json").read_text(),
                '{"legacy": true}',
            )
            self.assertFalse((config_dir / "workkit.env").exists())


if __name__ == "__main__":
    unittest.main()
