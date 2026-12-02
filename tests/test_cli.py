import tests  # noqa: F401  (registers this checkout's src/ as the workkit package)
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from workkit import catalog, cli, packages, paths

ROOT = Path(__file__).resolve().parents[1]
HOOK = """\
import json
import os
import pathlib

home = pathlib.Path.home()
config = pathlib.Path(os.environ["XDG_CONFIG_HOME"]) / "opencode"
data = pathlib.Path(os.environ["XDG_DATA_HOME"]) / "opencode"
markers = (("stage", home / "staged.txt"), ("publish", home / "published.txt"),
           ("config merge", config / "opencode.json"), ("manifest", data / "workkit-manifest.json"))
for label, path in markers:
    if not path.is_file():
        raise SystemExit(f"post_install ran before {label}")
value = json.loads((config / "opencode.json").read_text(encoding="utf-8"))
if not value.get("plugins") or not (value.get("mcp") or {}).get("servers"):
    raise SystemExit("post_install ran before the config merge")
value = {"model": "engram"}
(config / "opencode.json").write_text(json.dumps(value), encoding="utf-8")
(config / "plugins").mkdir(parents=True, exist_ok=True)
(config / "plugins" / "engram.ts").write_text("// engram\\n", encoding="utf-8")
with (home / "post-install.txt").open("a", encoding="utf-8") as stream:
    stream.write("ok\\n")
"""


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.sandbox = Path(self.temporary.name)
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        paths.sandbox(self.sandbox)
        self.repo = self.sandbox / "repo"
        self.repo.mkdir()
        for name in ("requirements.json", "requirements-lock.json", ".env.example"):
            shutil.copy2(ROOT / name, self.repo / name)
        shutil.copytree(ROOT / "setup" / "instructions", self.repo / "setup" / "instructions")
        shutil.copytree(ROOT / "setup" / "skills", self.repo / "setup" / "skills")
        shutil.copytree(ROOT / "setup" / "plugins", self.repo / "setup" / "plugins",
                        ignore=shutil.ignore_patterns("node_modules", "tests"))
        shutil.copytree(ROOT / "setup" / "mcp", self.repo / "setup" / "mcp")
        os.environ["WORKKIT_REPO_ROOT"] = str(self.repo)
        self.hook = self.sandbox / "post_install.py"
        self.hook.write_text(HOOK, encoding="utf-8")
        self._set_post_install({"run": f'"{sys.executable}" "{self.hook}"',
                                "creates": ["plugins/engram.ts"]})
        self.calls = []

    def _set_post_install(self, step):
        path = self.repo / "requirements.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for package in data["packages"]:
            if package["id"] == "engram":
                package["post_install"] = [step]
                break
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def _set_enabled(self, ident, value):
        path = self.repo / "requirements.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for package in data["packages"]:
            if package["id"] == ident:
                package["enabled"] = value
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def _set_mcp_disabled(self, ident, value):
        path = self.repo / "requirements.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for package in data["packages"]:
            if package["id"] == ident:
                package["mcp"]["disabled"] = value
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def _fake_stage(self, package, lock, target, *, previous=None, refresh=False,
                    fresh=False, refresh_skill=True):
        self.calls.append((package["id"], refresh, refresh_skill, fresh))
        if package["id"] == "engram":
            (Path.home() / "staged.txt").write_text("staged", encoding="utf-8")
        entry = {"kind": package["kind"], "version": catalog.version_of(package, lock)}
        if package["kind"] in ("release", "uv-mcp", "npm-cli"):
            entry["bin"] = package["bin"] + (".exe" if target.platform == "windows" else "")
            binary = paths.bin_dir() / entry["bin"]
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.write_text("x", encoding="utf-8")
        if package["kind"] == "npm-plugin":
            entry["plugin"] = package["package"]
        if package["kind"] == "local-plugin":
            entry["plugins"] = package["id"]
        if package.get("mcp"):
            entry["mcp"] = package["mcp"]["name"]
        if package.get("local_skill"):
            entry["skill"] = package["local_skill"]
        if package["kind"] == "skill":
            entry["skill"] = package["id"]
        return entry

    def _fake_publish(self, entry):
        if entry.get("skill"):
            path = paths.config_dir() / "skills" / entry["skill"] / "SKILL.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x", encoding="utf-8")
        (Path.home() / "published.txt").write_text("published", encoding="utf-8")

    def _run(self, *arguments):
        current = os.environ.get("PATH", "")
        with mock.patch("workkit.cli.packages.stage", side_effect=self._fake_stage), \
             mock.patch("workkit.cli.packages.publish", side_effect=self._fake_publish), \
             mock.patch("workkit.cli.packages.resolve", side_effect=lambda root, req, lock, **kw: lock), \
             mock.patch("workkit.cli.env.apply") as apply, \
             mock.patch.dict(os.environ, {"PATH": str(paths.bin_dir()) + os.pathsep + current}):
            code = cli.main([*arguments, "--sandbox", str(self.sandbox)])
        self.apply = apply
        return code

    def test_help_lists_four_commands_and_hides_dev_flags(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            cli.main(["--help"])
        self.assertEqual(raised.exception.code, 0)
        text = output.getvalue()
        for name in ("install", "update", "check", "uninstall"):
            self.assertIn(name, text)
        for hidden in ("--sandbox", "--dry-run", "--data-root", "--platform", "--env-file", "sync"):
            self.assertNotIn(hidden, text)

    def test_install_writes_the_native_layout_and_filters_agents(self):
        config_dir = paths.config_dir()
        config_dir.mkdir(parents=True)
        (config_dir / ".env").write_text(
            "EXA_API_KEY=value\nP4DA_BASE_URL=https://example.invalid\n", encoding="utf-8")
        self.assertEqual(self._run("install"), 0)
        self.apply.assert_called_once()
        values = self.apply.call_args.args[0]
        self.assertIn("EXA_API_KEY", values)
        self.assertIn("P4DA_BASE_URL", values)
        value = json.loads((config_dir / "opencode.json").read_text(encoding="utf-8"))
        self.assertIn("@dietrichgebert/ponytail@5.3.3", value["plugins"])
        self.assertFalse(any("x-workkit" in str(entry) or "x-custom-providers" in str(entry)
                             for entry in value["plugins"]))
        self.assertTrue(value["mcp"]["servers"]["exa"]["disabled"])
        self.assertTrue(value["mcp"]["servers"]["x_forum_4pda"]["disabled"])
        self.assertFalse(value["mcp"]["servers"]["engram"].get("disabled"))
        agents = (config_dir / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("components/taskmd.md", agents)
        self.assertNotIn("components/ponytail.md", agents)
        self.assertNotIn("components/markitdown.md", agents)
        self.assertTrue((config_dir / "skills" / "x-playwright-cli" / "SKILL.md").is_file())
        self.assertEqual((Path.home() / "post-install.txt").read_text(encoding="utf-8").count("ok"), 1)
        manifest = catalog.load_manifest(paths.data_dir())
        enabled = {package["id"] for package in catalog.enabled(catalog.load_requirements(self.repo))}
        self.assertEqual(set(manifest["installed"]), enabled)
        self.assertEqual(manifest["installed"]["engram"]["creates"], ["plugins/engram.ts"])
        self.assertEqual(len(self.calls), len(enabled))

    def test_post_install_is_skipped_until_version_or_creates_change(self):
        self.assertEqual(self._run("install"), 0)
        marker = Path.home() / "post-install.txt"
        self.assertEqual(marker.read_text(encoding="utf-8").count("ok"), 1)
        self.assertEqual(self._run("install"), 0)
        self.assertEqual(marker.read_text(encoding="utf-8").count("ok"), 1)
        (paths.config_dir() / "plugins" / "engram.ts").unlink()
        self.assertEqual(self._run("install"), 0)
        self.assertEqual(marker.read_text(encoding="utf-8").count("ok"), 2)
        self.assertEqual(self._run("install"), 0)
        self.assertEqual(marker.read_text(encoding="utf-8").count("ok"), 2)

    def test_catalog_disabled_is_cleared_when_the_flag_is_removed(self):
        self.assertEqual(self._run("install"), 0)
        value = json.loads((paths.config_dir() / "opencode.json").read_text(encoding="utf-8"))
        self.assertTrue(value["mcp"]["servers"]["exa"]["disabled"])
        self.assertIn("exa", catalog.load_manifest(paths.data_dir())["catalog_disabled"])
        self._set_mcp_disabled("exa", False)
        self.assertEqual(self._run("install"), 0)
        value = json.loads((paths.config_dir() / "opencode.json").read_text(encoding="utf-8"))
        self.assertNotIn("disabled", value["mcp"]["servers"]["exa"])
        self.assertNotIn("exa", catalog.load_manifest(paths.data_dir())["catalog_disabled"])

    def test_fresh_keeps_the_legacy_providers_json(self):
        plugin_source = self.repo / "setup" / "plugins" / "x-custom-providers"
        (plugin_source / "providers.json").write_text('{"repo": true}', encoding="utf-8")
        legacy = paths.data_dir().parent / "opencode-workkit" / "plugins" / "x-custom-providers"
        legacy.mkdir(parents=True)
        (legacy / "providers.json").write_text('{"legacy": true}', encoding="utf-8")
        self._set_post_install({"run": {"windows": "exit /b 0", "linux": "exit 0"}})
        real_stage = packages.stage
        def stage(package, lock, target, **options):
            if package["id"] == "x-custom-providers":
                return real_stage(package, lock, target, **options)
            return self._fake_stage(package, lock, target, **options)
        current = os.environ.get("PATH", "")
        with mock.patch("workkit.cli.packages.stage", side_effect=stage), \
             mock.patch("workkit.packages._run"), \
             mock.patch("workkit.cli.packages.resolve", side_effect=lambda root, req, lock, **kw: lock), \
             mock.patch("workkit.cli.env.apply"), \
             mock.patch.dict(os.environ, {"PATH": str(paths.bin_dir()) + os.pathsep + current}):
            code = cli.main(["install", "--fresh", "--sandbox", str(self.sandbox)])
        self.assertEqual(code, 0)
        target = paths.config_dir() / "plugins" / "x-custom-providers" / "providers.json"
        self.assertEqual(target.read_text(encoding="utf-8"), '{"legacy": true}')
        self.assertFalse((paths.data_dir().parent / "opencode-workkit").exists())

    def test_fresh_stage_failure_leaves_the_config_untouched(self):
        config_dir = paths.config_dir()
        config_dir.mkdir(parents=True)
        (config_dir / "notes.txt").write_text("old", encoding="utf-8")
        (config_dir / "opencode.json").write_text('{"model":"mine"}', encoding="utf-8")
        with mock.patch("workkit.cli.packages.stage", side_effect=OSError("network")), \
             mock.patch("workkit.cli.packages.resolve", side_effect=lambda root, req, lock, **kw: lock), \
             mock.patch("workkit.cli.env.apply"):
            code = cli.main(["install", "--fresh", "--sandbox", str(self.sandbox)])
        self.assertEqual(code, 1)
        self.assertTrue((config_dir / "notes.txt").is_file())
        self.assertEqual(json.loads((config_dir / "opencode.json").read_text())["model"], "mine")
        self.assertEqual(list(config_dir.parent.glob("opencode_backup_*")), [])

    def test_fresh_keeps_service_files_and_backs_up_everything(self):
        config_dir = paths.config_dir()
        config_dir.mkdir(parents=True)
        (config_dir / ".env").write_text("A=1\n", encoding="utf-8")
        for name in ("service.json", "cli.json", "tui.json"):
            (config_dir / name).write_text("{}", encoding="utf-8")
        (config_dir / "notes.txt").write_text("old", encoding="utf-8")
        (config_dir / "opencode.json").write_text('{"model":"mine"}', encoding="utf-8")
        (config_dir / "plugins" / "old").mkdir(parents=True)
        (config_dir / "plugins" / "old" / "package.json").write_text("{}", encoding="utf-8")
        (config_dir / "skills" / "old").mkdir(parents=True)
        (config_dir / "skills" / "old" / "SKILL.md").write_text("old", encoding="utf-8")
        self.assertEqual(self._run("install", "--fresh"), 0)
        self.assertTrue((config_dir / ".env").exists())
        for name in ("service.json", "cli.json", "tui.json"):
            self.assertTrue((config_dir / name).exists())
        self.assertFalse((config_dir / "notes.txt").exists())
        value = json.loads((config_dir / "opencode.json").read_text(encoding="utf-8"))
        self.assertEqual(value["model"], "engram")
        self.assertTrue(any("ponytail" in str(entry) for entry in value["plugins"]))
        self.assertIn("engram", value["mcp"]["servers"])
        backups = list(config_dir.parent.glob("opencode_backup_*"))
        self.assertEqual(len(backups), 1)
        for name in (".env", "service.json", "cli.json", "tui.json", "notes.txt", "opencode.json"):
            self.assertTrue((backups[0] / name).is_file(), name)
        self.assertTrue((backups[0] / "plugins" / "old" / "package.json").is_file())
        self.assertTrue((backups[0] / "skills" / "old" / "SKILL.md").is_file())
        self.assertFalse((config_dir / "plugins" / "old").exists())
        self.assertTrue((config_dir / "skills" / "x-playwright-cli" / "SKILL.md").is_file())
        self.assertEqual((Path.home() / "post-install.txt").read_text(encoding="utf-8").count("ok"), 1)
        self.assertTrue(all(call[3] for call in self.calls))
        enabled = {package["id"] for package in catalog.enabled(catalog.load_requirements(self.repo))}
        self.assertEqual(len(self.calls), len(enabled))

    def test_post_install_failure_respects_allow_failure(self):
        command = {"windows": "exit /b 7", "linux": "exit 7"}
        creates = ["plugins/engram.ts"]
        self._set_post_install({"run": command, "allow_failure": True, "creates": creates})
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(self._run("install"), 0)
        self.assertIn("post_install failed (ignored)", errors.getvalue())
        self.assertTrue((paths.config_dir() / "opencode.json").is_file())
        self._set_post_install({"run": command, "allow_failure": False, "creates": creates})
        self.assertEqual(self._run("install"), 1)
        self.assertTrue((paths.config_dir() / "opencode.json").is_file())

    def test_post_install_runs_after_publish_and_config_merge(self):
        self.assertEqual(self._run("install", "--fresh"), 0)
        value = json.loads((paths.config_dir() / "opencode.json").read_text(encoding="utf-8"))
        self.assertEqual(value["model"], "engram")
        self.assertTrue(any("ponytail" in str(entry) for entry in value["plugins"]))
        self.assertIn("engram", value["mcp"]["servers"])
        self.assertEqual((Path.home() / "post-install.txt").read_text(encoding="utf-8").count("ok"), 1)

    def test_fresh_backup_does_not_descend_into_a_junction(self):
        if os.name != "nt": self.skipTest("NTFS junction")
        config_dir = paths.config_dir()
        config_dir.mkdir(parents=True)
        target = self.sandbox / "outside"
        target.mkdir()
        (target / "keep.txt").write_text("keep", encoding="utf-8")
        junction = config_dir / "linked"
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(target)],
                                capture_output=True, text=True)
        if result.returncode: self.skipTest("junction creation is unavailable")
        backup = cli._fresh_backup(config_dir)
        self.assertTrue(backup.is_dir())
        self.assertTrue((target / "keep.txt").is_file())
        self.assertFalse(junction.exists())

    def test_fresh_hook_failure_prints_the_full_backup_path(self):
        config_dir = paths.config_dir()
        config_dir.mkdir(parents=True)
        (config_dir / "opencode.json").write_text('{"model":"mine"}', encoding="utf-8")
        (config_dir / "AGENTS.md").write_text("my agents", encoding="utf-8")
        (config_dir / "tui.json").write_text('{"keep":"tui"}', encoding="utf-8")
        (config_dir / "notes.txt").write_text("old", encoding="utf-8")
        (config_dir / "plugins" / "keep").mkdir(parents=True)
        (config_dir / "plugins" / "keep" / "index.ts").write_text("// keep\n", encoding="utf-8")
        self._set_post_install({"run": {"windows": "exit /b 7", "linux": "exit 7"}})
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(self._run("install", "--fresh"), 1)
        self.assertEqual((config_dir / "tui.json").read_text(encoding="utf-8"), '{"keep":"tui"}')
        self.assertFalse((config_dir / "notes.txt").exists())
        self.assertFalse((config_dir / "plugins" / "keep").exists())
        backups = list(config_dir.parent.glob("opencode_backup_*"))
        self.assertEqual(len(backups), 1)
        self.assertIn(f"fresh backup: {backups[0]}", errors.getvalue())
        self.assertEqual((backups[0] / "opencode.json").read_text(encoding="utf-8"), '{"model":"mine"}')
        self.assertEqual((backups[0] / "notes.txt").read_text(encoding="utf-8"), "old")
        self.assertNotEqual((config_dir / "opencode.json").read_text(encoding="utf-8"), '{"model":"mine"}')
        self.assertTrue(list((paths.data_dir() / "workkit-backups").glob("*/opencode.json")))
        self.assertFalse((Path.home() / "post-install.txt").exists())

    def test_post_install_timeout_fails_and_allow_failure_survives_it(self):
        creates = ["plugins/engram.ts"]
        self._set_post_install({"run": "x", "timeout_secs": 1, "creates": creates})
        with mock.patch("workkit.packages.subprocess.run",
                        side_effect=subprocess.TimeoutExpired("x", 1)):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(self._run("install"), 1)
        self._set_post_install({"run": "x", "timeout_secs": 1, "allow_failure": True,
                                "creates": creates})
        with mock.patch("workkit.packages.subprocess.run",
                        side_effect=subprocess.TimeoutExpired("x", 1)):
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(self._run("install"), 0)
        self.assertIn("post_install failed (ignored)", errors.getvalue())

    def test_disabling_a_package_removes_its_declared_creates(self):
        self.assertEqual(self._run("install"), 0)
        plugin = paths.config_dir() / "plugins" / "engram.ts"
        self.assertTrue(plugin.is_file())
        self._set_enabled("engram", False)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self._run("check")
        self.assertIn("engram: pending removal", output.getvalue())
        self.assertIn("plugins/engram.ts", output.getvalue())
        self.assertEqual(self._run("install"), 0)
        self.assertFalse(plugin.exists())
        manifest = catalog.load_manifest(paths.data_dir())
        self.assertNotIn("engram", manifest["installed"])
        value = json.loads((paths.config_dir() / "opencode.json").read_text(encoding="utf-8"))
        self.assertNotIn("engram", value["mcp"]["servers"])

    def test_update_leaves_skills_and_agents_alone_unless_all(self):
        self.assertEqual(self._run("install"), 0)
        agents = paths.config_dir() / "AGENTS.md"
        agents.write_text("sentinel", encoding="utf-8")
        self.calls.clear()
        self.assertEqual(self._run("update"), 0)
        self.assertNotIn("grilling", [call[0] for call in self.calls])
        self.assertEqual(agents.read_text(encoding="utf-8"), "sentinel")
        self.calls.clear()
        self.assertEqual(self._run("update", "--all"), 0)
        self.assertIn("grilling", [call[0] for call in self.calls if call[1]])
        self.assertNotEqual(agents.read_text(encoding="utf-8"), "sentinel")

    def _populate(self):
        target = paths.detect_platform()
        requirements = catalog.load_requirements(self.repo)
        lock = catalog.load_lock(self.repo)
        config_dir, data, binaries = paths.config_dir(), paths.data_dir(), paths.bin_dir()
        for directory in (config_dir, data, binaries):
            directory.mkdir(parents=True, exist_ok=True)
        manifest = {"installed": {}, "env_disabled": []}
        value = {"plugins": [], "mcp": {"servers": {}}}
        for package in catalog.enabled(requirements):
            ident, kind = package["id"], package["kind"]
            entry = {"kind": kind}
            version = catalog.version_of(package, lock)
            if kind == "npm-plugin":
                entry.update(version=version, plugin=package["package"])
                value["plugins"].append(f"{package['package']}@{version}")
            elif kind == "local-plugin":
                entry["version"] = version
                entry["digest"] = packages.source_digest(package)
                plugin = config_dir / "plugins" / ident / "package.json"
                plugin.parent.mkdir(parents=True)
                plugin.write_text("{}", encoding="utf-8")
            elif kind in ("release", "uv-mcp", "npm-cli"):
                name = package["bin"] + (".exe" if target.platform == "windows" else "")
                entry.update(version=version, bin=name)
                (binaries / name).write_text("x", encoding="utf-8")
                if kind == "npm-cli":
                    entry["npm"] = f"npm/{ident}"
                    (data / "npm" / ident / "node_modules").mkdir(parents=True)
                    if package.get("local_skill"):
                        entry["skill"] = package["local_skill"]
                        path = config_dir / "skills" / package["local_skill"] / "SKILL.md"
                        path.parent.mkdir(parents=True)
                        path.write_text("x", encoding="utf-8")
            elif kind == "skill":
                entry["version"] = version
                entry["skill"] = ident
                skill = config_dir / "skills" / ident / "SKILL.md"
                skill.parent.mkdir(parents=True)
                skill.write_text("x", encoding="utf-8")
            elif kind == "local-mcp":
                entry["script"] = f"mcp/{package['script']}"
                entry["digest"] = packages.source_digest(package)
                script = data / "mcp" / package["script"]
                script.parent.mkdir(parents=True, exist_ok=True)
                script.write_text("x", encoding="utf-8")
                entry["mcp"] = package["mcp"]["name"]
            elif kind == "remote-mcp":
                entry["mcp"] = package["mcp"]["name"]
            if package.get("mcp"):
                value["mcp"]["servers"][package["mcp"]["name"]] = {
                    "type": "local", "command": ["x"],
                    "disabled": bool(package["mcp"].get("disabled")),
                }
            creates = sorted({path for step in package.get("post_install", [])
                              for path in step.get("creates", [])})
            for relative in creates:
                created = config_dir / relative
                created.parent.mkdir(parents=True, exist_ok=True)
                created.write_text("x", encoding="utf-8")
            if creates: entry["creates"] = creates
            manifest["installed"][ident] = entry
        (config_dir / "AGENTS.md").write_text("x", encoding="utf-8")
        (config_dir / "opencode.json").write_text(json.dumps(value), encoding="utf-8")
        catalog.save_manifest(data, manifest)
        return binaries / ("engram.exe" if target.platform == "windows" else "engram")

    def test_check_reports_ok_then_a_missing_binary_creates_or_server(self):
        engine = self._populate()
        plugin = paths.config_dir() / "plugins" / "engram.ts"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self._run("check"), 0)
            engine.unlink()
            self.assertEqual(self._run("check"), 1)
            engine.write_text("x", encoding="utf-8")
            plugin.unlink()
            self.assertEqual(self._run("check"), 1)
            plugin.write_text("x", encoding="utf-8")
            value = json.loads((paths.config_dir() / "opencode.json").read_text(encoding="utf-8"))
            del value["mcp"]["servers"]["engram"]
            (paths.config_dir() / "opencode.json").write_text(json.dumps(value), encoding="utf-8")
            self.assertEqual(self._run("check"), 1)

    def test_check_fails_when_local_sources_changed(self):
        self._populate()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self._run("check"), 0)
        source = self.repo / "setup" / "plugins" / "x-workkit" / "commands.ts"
        source.write_text(source.read_text(encoding="utf-8") + "\n// changed\n", encoding="utf-8")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(self._run("check"), 1)
        self.assertIn("x-workkit: local sources changed (run workkit install)", output.getvalue())

    def test_check_fails_when_bin_dir_is_not_on_path(self):
        self._populate()
        current = os.environ.get("PATH", "")
        without = os.pathsep.join(
            part for part in current.split(os.pathsep)
            if os.path.normcase(os.path.normpath(part)) != os.path.normcase(os.path.normpath(str(paths.bin_dir()))))
        output = io.StringIO()
        with mock.patch.dict(os.environ, {"PATH": without}), contextlib.redirect_stdout(output):
            code = cli.main(["check", "--sandbox", str(self.sandbox)])
        self.assertEqual(code, 1)
        self.assertIn("not in PATH", output.getvalue())

    def test_empty_sandbox_is_rejected(self):
        self.assertEqual(cli.main(["check", "--sandbox", ""]), 1)

    def test_dirty_ignores_the_generated_lock_file(self):
        root = self.sandbox / "clone"
        (root / ".git").mkdir(parents=True)
        clean = mock.Mock(stdout="", returncode=0)
        with mock.patch("workkit.cli.subprocess.run", side_effect=[clean, clean]) as run:
            self.assertFalse(cli._dirty(root))
        self.assertEqual(run.call_args_list[0].args[0][-2:],
                         [".", ":(exclude)requirements-lock.json"])

    def test_uninstall_removes_a_clean_clone_and_keeps_config_and_backups(self):
        self.assertEqual(self._run("install"), 0)
        data = paths.data_dir()
        stamp = data / "workkit-backups" / "2026-01-01"
        stamp.mkdir(parents=True)
        (stamp / "opencode.json").write_text("old", encoding="utf-8")
        first = data / "workkit-backups" / "first"
        first.mkdir(parents=True)
        (first / "opencode.json").write_text("first", encoding="utf-8")
        (data / "env.sh").write_text("export EXA_API_KEY=x\n", encoding="utf-8")
        clone = paths.cache_root()
        clone.mkdir(parents=True)
        subprocess.run(["git", "-C", str(clone), "init"], capture_output=True, text=True)
        subprocess.run(["git", "-C", str(clone), "remote", "add", "origin", paths.REPOSITORY],
                       capture_output=True, text=True)
        with mock.patch("workkit.cli._dirty", return_value=True):
            self.assertEqual(self._run("uninstall"), 1)
        self.assertTrue(clone.exists())
        with mock.patch("workkit.cli._uninstall_cli") as uninstall_cli:
            self.assertEqual(self._run("uninstall", "--force"), 0)
        uninstall_cli.assert_called_once()
        self.assertTrue((data / "workkit-manifest.json").exists())
        self.assertTrue((stamp / "opencode.json").is_file())
        self.assertEqual((first / "opencode.json").read_text(encoding="utf-8"), "first")
        self.assertTrue((data / "env.sh").exists())
        self.assertFalse(clone.exists())
        self.assertTrue((paths.config_dir() / "opencode.json").exists())

    def test_uninstall_keeps_a_foreign_cache_directory(self):
        clone = paths.cache_root()
        clone.mkdir(parents=True)
        (clone / "keep.txt").write_text("keep", encoding="utf-8")
        with mock.patch("workkit.cli._uninstall_cli") as uninstall_cli:
            self.assertEqual(self._run("uninstall", "--force"), 0)
        uninstall_cli.assert_called_once()
        self.assertTrue((clone / "keep.txt").is_file())


if __name__ == "__main__":
    unittest.main()
