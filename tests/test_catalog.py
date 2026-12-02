import tests  # noqa: F401  (registers this checkout's src/ as the workkit package)
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from workkit import catalog, paths

ROOT = Path(__file__).resolve().parents[1]
ENABLED_OFF = {"rea", "mcp-builder", "egm-drift-report", "untangle-codebase", "domain-modeling"}
MCP_OFF = {"exa", "tavily", "duckduckgo", "huggingface-remote", "x-4pda", "x-genius", "markitdown-mcp"}


class RequirementsTests(unittest.TestCase):
    def test_catalog_has_all_33_packages_and_no_hashes(self):
        packages = catalog.load_requirements(ROOT)
        self.assertEqual(len(packages), 33)
        self.assertEqual({package["id"] for package in packages if not package["enabled"]}, ENABLED_OFF)
        self.assertEqual({package["id"] for package in packages if package.get("mcp", {}).get("disabled")}, MCP_OFF)
        self.assertIn("jscpd", {package["id"] for package in catalog.enabled(packages)})
        text = (ROOT / "requirements.json").read_text(encoding="utf-8").lower()
        self.assertNotIn("sha256", text)
        skills = [package for package in packages if package["kind"] == "skill"]
        self.assertEqual(len(skills), 14)
        self.assertTrue(all({"repo", "path"} <= set(package) for package in skills))

    def test_post_install_forms_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "requirements.json"
            valid = [
                {"run": "echo ok"},
                {"run": {"windows": "echo win", "linux": "echo linux"},
                 "timeout_secs": 5, "allow_failure": True},
                {"run": "engram setup opencode", "creates": ["plugins/engram.ts"]},
            ]
            path.write_text(json.dumps({"packages": [
                {"id": "x", "kind": "local-plugin", "post_install": valid}]}), encoding="utf-8")
            self.assertEqual(catalog.load_requirements(directory)[0]["post_install"], valid)
            invalid = [
                [{"timeout_secs": 1}],
                [{"run": "x", "other": 1}],
                [{"run": {"windows": "a"}}],
                [{"run": {"windows": "a", "linux": "b", "darwin": "c"}}],
                [{"run": 1}],
                [{"run": ""}],
                [{"run": "x", "timeout_secs": 0}],
                [{"run": "x", "timeout_secs": True}],
                [{"run": "x", "allow_failure": 1}],
                [{"run": "x", "creates": "plugins/x.ts"}],
                [{"run": "x", "creates": ["/plugins/x.ts"]}],
                [{"run": "x", "creates": ["../x.ts"]}],
                [{"run": "x", "creates": ["a\\b.ts"]}],
                [{"run": "x", "creates": ["C:/x.ts"]}],
                [{"run": "x", "creates": ["plugins/x:stream.ts"]}],
                [{"run": "x", "creates": [1]}],
                [{"run": "x", "creates": [""]}],
            ]
            for steps in invalid:
                path.write_text(json.dumps({"packages": [
                    {"id": "x", "kind": "local-plugin", "post_install": steps}]}), encoding="utf-8")
                with self.assertRaises(catalog.CatalogError, msg=steps):
                    catalog.load_requirements(directory)

    def test_invalid_package_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "requirements.json"
            for package in (
                {"id": "x", "kind": "unknown"},
                {"id": "Bad Id", "kind": "skill", "repo": "a/b", "path": "skills/x"},
                {"id": "x", "kind": "release", "repo": "a/b", "asset": {"linux": "a"}, "bin": "x"},
                {"id": "x", "kind": "remote-mcp", "mcp": {"name": "x"}},
                {"id": "x", "kind": "npm-cli", "package": "pkg", "bin": "../evil"},
                {"id": "x", "kind": "local-mcp", "source": "a", "script": "a/b", "deps": ["d"]},
                {"id": "x", "kind": "npm-cli", "package": "pkg", "bin": "ok", "local_skill": "a/b"},
                {"id": "x", "kind": "skill", "repo": "a/b", "path": "../escape"},
            ):
                path.write_text(json.dumps({"packages": [package]}), encoding="utf-8")
                with self.assertRaises(catalog.CatalogError, msg=package):
                    catalog.load_requirements(directory)

    def test_duplicate_ids_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            package = {"id": "x", "kind": "local-plugin"}
            (Path(directory) / "requirements.json").write_text(
                json.dumps({"packages": [package, package]}), encoding="utf-8"
            )
            with self.assertRaises(catalog.CatalogError):
                catalog.load_requirements(directory)


class LockTests(unittest.TestCase):
    def test_lock_covers_every_external_package(self):
        packages = catalog.load_requirements(ROOT)
        lock = catalog.load_lock(ROOT)
        self.assertEqual(len([p for p in packages if catalog.external(p)]), 26)
        for package in packages:
            if catalog.external(package):
                self.assertTrue(catalog.version_of(package, lock), package["id"])
        self.assertRegex(lock["releases"]["taskmd"]["tag"], r"^v\d+\.\d+\.\d+$")
        for ident in ("engram", "codebase-memory-mcp", "taskmd", "ast-grep"):
            assets = lock["releases"][ident]["assets"]
            self.assertEqual(
                set(assets), {"linux-x86_64", "linux-arm64", "windows-x86_64", "windows-arm64"}
            )
            for asset in assets.values():
                self.assertRegex(asset["sha256"], r"^[a-f0-9]{64}$")
                self.assertTrue(asset["url"].startswith("https://github.com/"))
        self.assertEqual(len(lock["skills"]), 14)
        for ident, entry in lock["skills"].items():
            self.assertRegex(entry["commit"], r"^[a-f0-9]{40}$", ident)
            self.assertIn("SKILL.md", entry["files"], ident)
            self.assertLessEqual(len(entry["files"]), 32, ident)
            for name, item in entry["files"].items():
                self.assertNotIn("..", name.split("/"))
                self.assertRegex(item["sha256"], r"^[a-f0-9]{64}$")


class PathTests(unittest.TestCase):
    def test_sandbox_redirects_every_writable_path(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            root = paths.sandbox(directory)
            self.assertTrue(paths.sandboxed())
            self.assertEqual(paths.config_dir(), root / "config" / "opencode")
            self.assertEqual(paths.data_dir(), root / "data" / "opencode")
            self.assertEqual(paths.bin_dir(), root / "home" / ".local" / "bin")
            self.assertEqual(paths.cache_root(), root / "cache" / "opencode-xg-workkit")
            self.assertEqual(Path.home(), root / "home")

    def test_atomic_write_rotates_a_locked_target(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "tool.exe"
            target.write_bytes(b"old")
            real_replace = os.replace
            calls = []

            def flaky(source, destination):
                calls.append(destination)
                if len(calls) == 1:
                    raise PermissionError("locked")
                return real_replace(source, destination)

            with mock.patch("workkit.paths.os.replace", side_effect=flaky):
                paths.atomic_write(target, b"new", 0o755)
            self.assertEqual(target.read_bytes(), b"new")
            self.assertEqual((target.parent / "tool.exe.old").read_bytes(), b"old")

    def test_atomic_write_keeps_a_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "real.json"
            target.write_text("old", encoding="utf-8")
            link = Path(directory) / "link.json"
            try: link.symlink_to(target)
            except OSError: self.skipTest("symlinks are unavailable")
            paths.atomic_write(link, b"new")
            self.assertTrue(link.is_symlink())
            self.assertEqual(target.read_bytes(), b"new")

    def test_remove_path_removes_a_junction_without_its_target(self):
        if os.name != "nt": self.skipTest("NTFS junction")
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target"
            target.mkdir()
            (target / "keep.txt").write_text("keep", encoding="utf-8")
            junction = Path(directory) / "junction"
            result = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(target)],
                                    capture_output=True, text=True)
            if result.returncode: self.skipTest("junction creation is unavailable")
            paths.remove_path(junction)
            self.assertFalse(junction.exists())
            self.assertTrue((target / "keep.txt").is_file())

    def test_pull_clone_resets_the_lock_then_reports_stderr(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            paths.sandbox(directory)
            clone = paths.cache_root()
            clone.mkdir(parents=True)
            (clone / "requirements.json").write_text("{}", encoding="utf-8")
            os.environ["WORKKIT_REPO_ROOT"] = str(clone)
            result = mock.Mock(returncode=1, stdout="", stderr="denied")
            with mock.patch("workkit.paths.subprocess.run", return_value=result) as run:
                with self.assertRaises(OSError) as raised:
                    paths.pull_clone()
            self.assertIn("denied", str(raised.exception))
            self.assertEqual(run.call_args_list[0].args[0][-3:],
                             ["checkout", "--", "requirements-lock.json"])


class ManifestTests(unittest.TestCase):
    def test_manifest_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = catalog.load_manifest(directory)
            self.assertEqual(manifest, {"installed": {}, "env_disabled": [], "catalog_disabled": []})
            manifest["installed"]["exa"] = {"kind": "remote-mcp", "mcp": "exa"}
            manifest["env_disabled"] = ["exa"]
            manifest["catalog_disabled"] = ["tavily"]
            catalog.save_manifest(directory, manifest)
            self.assertEqual(catalog.load_manifest(directory), manifest)

    def test_managed_clone_lock_stays_in_the_clone(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            paths.sandbox(directory)
            clone = paths.cache_root()
            clone.mkdir(parents=True)
            primary, fallback = catalog._lock_paths(clone)
            self.assertEqual(primary, clone / "requirements-lock.json")
            self.assertIsNone(fallback)
            catalog.save_lock(clone, {"npm": {"x": {"version": "1"}}})
            self.assertTrue((clone / "requirements-lock.json").is_file())
            self.assertFalse((paths.data_dir() / "requirements-lock.json").exists())
            paths.data_dir().mkdir(parents=True)
            (paths.data_dir() / "requirements-lock.json").write_text(
                '{"npm": {"x": {"version": "0"}}}', encoding="utf-8")
            self.assertEqual(catalog.load_lock(clone), {"npm": {"x": {"version": "1"}}})

    def test_sandbox_lock_stays_out_of_the_checkout(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=False):
            paths.sandbox(directory)
            before = (ROOT / "requirements-lock.json").read_text(encoding="utf-8")
            catalog.save_lock(ROOT, {"npm": {}})
            self.assertTrue((paths.data_dir() / "requirements-lock.json").is_file())
            self.assertEqual((ROOT / "requirements-lock.json").read_text(encoding="utf-8"), before)
            self.assertEqual(catalog.load_lock(ROOT), {"npm": {}})


if __name__ == "__main__":
    unittest.main()
