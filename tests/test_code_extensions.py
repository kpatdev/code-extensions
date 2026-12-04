"""Stdlib tests for code_extensions.py. Run: uv run python -m unittest discover tests"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import code_extensions as ce  # noqa: E402


def entry(ext_id: str, folder: str | None, version: str = "1.0.0") -> dict:
    e: dict = {"identifier": {"id": ext_id}, "version": version}
    if folder is not None:
        e["relativeLocation"] = folder
    return e


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ext_dir = self.root / "extensions"
        self.ext_dir.mkdir()
        self.user_dir = self.root / "userdata"
        (self.user_dir / "User").mkdir(parents=True)
        self.editor = ce.Editor(
            key="test", name="Test", cli=self.root / "bin" / "test",
            data_folder=".test", user_data_dir=self.user_dir,
            extensions_root=self.ext_dir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def folder(self, name: str, manifest: bool = True) -> None:
        path = self.ext_dir / name
        path.mkdir()
        if manifest:
            (path / "package.json").write_text("{}")

    def registry(self, entries: list[dict]) -> None:
        (self.ext_dir / "extensions.json").write_text(json.dumps(entries))

    def profile(self, name: str, entries: list[dict] | str) -> None:
        path = self.user_dir / "User" / "profiles" / name
        path.mkdir(parents=True)
        text = entries if isinstance(entries, str) else json.dumps(entries)
        (path / "extensions.json").write_text(text)

    def state(self, cli: dict[str, str] | None) -> ce.ExtensionState:
        result = ({}, "boom") if cli is None else (cli, "")
        with mock.patch.object(ce, "read_cli_extensions", return_value=result):
            return ce.inspect(self.editor)


class ClassifyTests(Fixture):
    def test_stale_folder_does_not_make_extension_ok(self) -> None:
        self.folder("pub.ext-1.0.0")  # stale, still on disk
        self.registry([entry("pub.ext", "pub.ext-2.0.0", "2.0.0")])  # registered one is gone
        buckets = ce.classify(self.state({"pub.ext": "2.0.0"}))
        self.assertEqual(buckets["ok"], [])
        self.assertEqual(buckets["ghost"], ["pub.ext"])

    def test_cli_failure_falls_back_to_registry(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        buckets = ce.classify(self.state(None))
        self.assertEqual(buckets["ok"], ["pub.ext"])
        self.assertEqual(buckets["broken"], [])

    def test_registered_folder_without_manifest_is_ghost(self) -> None:
        self.folder("pub.ext-1.0.0", manifest=False)
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        self.assertEqual(ce.classify(self.state({"pub.ext": "1.0.0"}))["ghost"], ["pub.ext"])

    def test_entry_without_folder_is_not_ok(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.registry([entry("pub.ext", None, "2.0.0")])
        self.assertNotIn("pub.ext", ce.classify(self.state(None))["ok"])

    def test_profile_only_extension_is_not_orphan(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.folder("other.ext-1.0.0")
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        self.profile("abc", [entry("other.ext", "other.ext-1.0.0")])
        self.assertEqual(ce.classify(self.state({"pub.ext": "1.0.0"}))["orphan"], [])


class CleanTests(Fixture):
    def test_stale_and_platform_duplicates_are_removable(self) -> None:
        for name in ("pub.ext-1.0.0", "pub.ext-2.0.0-universal", "pub.ext-2.0.0-darwin-arm64"):
            self.folder(name)
        self.registry([entry("pub.ext", "pub.ext-2.0.0-darwin-arm64", "2.0.0")])
        state = self.state({"pub.ext": "2.0.0"})
        self.assertIsNone(ce.clean_blocker(state))
        removable = {r.folder for r in ce.find_removable(state)}
        self.assertEqual(removable, {"pub.ext-1.0.0", "pub.ext-2.0.0-universal"})

    def test_profile_folders_are_kept(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.folder("other.ext-1.0.0")
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        self.profile("abc123", [entry("other.ext", "other.ext-1.0.0")])
        state = self.state({"pub.ext": "1.0.0"})
        self.assertIsNone(ce.clean_blocker(state))
        self.assertEqual(ce.find_removable(state), [])

    def test_nested_profile_registry_is_read(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.folder("other.ext-1.0.0")
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        self.profile("builtin/agents", [entry("other.ext", "other.ext-1.0.0")])
        self.assertEqual(ce.find_removable(self.state({"pub.ext": "1.0.0"})), [])

    def test_unreadable_profile_blocks_clean(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        self.profile("abc123", "{not json")
        self.assertIn("profile", ce.clean_blocker(self.state({"pub.ext": "1.0.0"})) or "")

    def test_entries_without_folder_block_clean(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.registry([entry("pub.ext", None)])
        self.assertIn("name no folder", ce.clean_blocker(self.state({"pub.ext": "1.0.0"})) or "")

    def test_location_path_is_used_when_relative_missing(self) -> None:
        self.folder("pub.ext-1.0.0")
        e = entry("pub.ext", None)
        e["location"] = {"path": str(self.ext_dir / "pub.ext-1.0.0")}
        self.registry([e])
        state = self.state({"pub.ext": "1.0.0"})
        self.assertIsNone(ce.clean_blocker(state))
        self.assertEqual(ce.find_removable(state), [])

    def test_duplicate_registry_entries_keep_both_folders(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.folder("pub.ext-1.0.0-universal")
        self.registry([entry("pub.ext", "pub.ext-1.0.0"), entry("pub.ext", "pub.ext-1.0.0-universal")])
        self.assertEqual(ce.find_removable(self.state({"pub.ext": "1.0.0"})), [])

    def test_cli_failure_and_disagreement_block_clean(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        self.assertIn("CLI unavailable", ce.clean_blocker(self.state(None)) or "")
        blocked = ce.clean_blocker(self.state({"pub.ext": "1.0.0", "new.ext": "1.0.0"}))
        self.assertIn("disagrees", blocked or "")

    def test_non_dict_registry_items_are_ignored(self) -> None:
        self.folder("pub.ext-1.0.0")
        (self.ext_dir / "extensions.json").write_text(
            json.dumps(["junk", 3, entry("pub.ext", "pub.ext-1.0.0")])
        )
        self.assertEqual(list(self.state({"pub.ext": "1.0.0"}).registry), ["pub.ext"])

    def test_profile_scan_ignores_global_storage(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        storage = self.user_dir / "User" / "profiles" / "abc" / "globalStorage" / "x.y"
        storage.mkdir(parents=True)
        (storage / "extensions.json").write_text('{"not": "a registry"}')
        state = self.state({"pub.ext": "1.0.0"})
        self.assertEqual(state.profile_error, "")
        self.assertIsNone(ce.clean_blocker(state))

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores permissions")
    def test_unreadable_profile_dir_blocks_clean(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        locked = self.user_dir / "User" / "profiles" / "locked"
        locked.mkdir(parents=True)
        locked.chmod(0)
        try:
            self.assertIn("profiles", ce.clean_blocker(self.state({"pub.ext": "1.0.0"})) or "")
        finally:
            locked.chmod(0o755)

    def test_symlinked_profile_is_read(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.folder("other.ext-1.0.0")
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        elsewhere = self.root / "dotfiles-profile"
        elsewhere.mkdir()
        (elsewhere / "extensions.json").write_text(json.dumps([entry("other.ext", "other.ext-1.0.0")]))
        profiles = self.user_dir / "User" / "profiles"
        profiles.mkdir()
        (profiles / "linked").symlink_to(elsewhere)
        self.assertEqual(ce.find_removable(self.state({"pub.ext": "1.0.0"})), [])

    def test_nested_profile_under_registered_parent_is_read(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.folder("other.ext-1.0.0")
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        self.profile("parent", [])
        self.profile("parent/child", [entry("other.ext", "other.ext-1.0.0")])
        self.assertEqual(ce.find_removable(self.state({"pub.ext": "1.0.0"})), [])

    def test_dangling_profile_symlink_blocks_clean(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        profiles = self.user_dir / "User" / "profiles"
        profiles.mkdir()
        (profiles / "gone").symlink_to(self.root / "missing-drive")
        self.assertIn("profiles", ce.clean_blocker(self.state({"pub.ext": "1.0.0"})) or "")

    def test_dangling_profiles_root_blocks_clean(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        (self.user_dir / "User" / "profiles").symlink_to(self.root / "unmounted")
        self.assertIn("broken symlink", ce.clean_blocker(self.state({"pub.ext": "1.0.0"})) or "")

    def test_missing_settings_folder_blocks_clean(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        (self.user_dir / "User").rmdir()
        self.assertIn("not found", ce.clean_blocker(self.state({"pub.ext": "1.0.0"})) or "")

    def test_vscode_appdata_overrides_settings_base(self) -> None:
        with mock.patch.dict(os.environ, {"VSCODE_APPDATA": str(self.root / "alt")}):
            self.assertEqual(ce._user_data_dir("Code"), self.root / "alt" / "Code")

    def test_unknown_settings_folder_blocks_clean(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        self.editor = ce.Editor("t", "T", self.root / "t", ".t", extensions_root=self.ext_dir)
        self.assertIn("settings folder unknown",
                      ce.clean_blocker(self.state({"pub.ext": "1.0.0"})) or "")

    def test_non_tty_refusal_counts_as_failure(self) -> None:
        self.folder("pub.ext-1.0.0")
        self.folder("pub.ext-0.9.0")
        self.registry([entry("pub.ext", "pub.ext-1.0.0")])
        state = self.state({"pub.ext": "1.0.0"})
        with mock.patch.object(ce.sys.stdin, "isatty", return_value=False), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ce.clean_editor(state, dry_run=False, assume_yes=False), (0, 1))
        self.assertTrue((self.ext_dir / "pub.ext-0.9.0").exists())

    def test_delete_folder_rejects_odd_paths(self) -> None:
        for bad in ("", ".", "..", "/etc", "a/b", f"..{os.sep}x"):
            self.assertIsNotNone(ce.delete_folder(self.editor, bad), bad)

    def test_delete_folder_unlinks_symlink_without_following(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("x")
        (self.ext_dir / "link-1.0.0").symlink_to(outside)
        self.assertIsNone(ce.delete_folder(self.editor, "link-1.0.0"))
        self.assertTrue((outside / "keep.txt").exists())
        self.assertFalse((self.ext_dir / "link-1.0.0").exists())

    def test_prune_obsolete_writes_in_place(self) -> None:
        obsolete = self.ext_dir / ".obsolete"
        obsolete.write_text(json.dumps({"a-1.0.0": True, "b-1.0.0": True}))
        ce.prune_obsolete_entries(self.editor, {"a-1.0.0"})
        self.assertEqual(json.loads(obsolete.read_text()), {"b-1.0.0": True})
        self.assertEqual(sorted(p.name for p in self.ext_dir.iterdir()), [".obsolete"])


class FilterTests(unittest.TestCase):
    def test_include_overrides_native_skip(self) -> None:
        kept, _ = ce.apply_filters({"google.geminicodeassist", "google.other"},
                                   ["google.gemini*"], [], skip_native=True)
        self.assertEqual(kept, {"google.geminicodeassist"})

    def test_native_skipped_without_include(self) -> None:
        kept, dropped = ce.apply_filters({"anysphere.x", "pub.y"}, [], [], skip_native=True)
        self.assertEqual((kept, dropped), ({"pub.y"}, {"anysphere.x"}))

    def test_wildcard_include_does_not_override_native_skip(self) -> None:
        kept, _ = ce.apply_filters({"anysphere.remote-ssh", "ms-vscode.remote-x"},
                                   ["*remote*"], [], skip_native=True)
        self.assertEqual(kept, {"ms-vscode.remote-x"})

    def test_extension_line_requires_version(self) -> None:
        self.assertTrue(ce.EXTENSION_LINE_RE.match("ms-python.python@2026.4.0"))
        self.assertFalse(ce.EXTENSION_LINE_RE.match("app.asar"))


class GalleryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "product.json"
        self.factory = {"version": "1.0", "commit": "aaa", "nameLong": "Fork ✓",
                        "extensionsGallery": {"serviceUrl": "https://fork/gallery"}}
        self.path.write_text(json.dumps(self.factory, indent="\t"))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def read(self) -> dict:
        return json.loads(self.path.read_text())

    def test_set_then_restore_round_trips_and_removes_backup(self) -> None:
        self.assertIsNone(ce.write_gallery(self.path, {"serviceUrl": "https://ms"}, dry_run=False))
        self.assertEqual(self.read()["extensionsGallery"], {"serviceUrl": "https://ms"})
        self.assertIn("✓", self.path.read_text())  # not escaped
        self.assertIsNone(ce.write_gallery(self.path, None, dry_run=False))
        self.assertEqual(self.read(), self.factory)
        self.assertFalse(ce.backup_path(self.path).exists())

    def test_backup_refreshed_after_app_update(self) -> None:
        ce.write_gallery(self.path, {"serviceUrl": "https://ms"}, dry_run=False)
        new_factory = {"version": "2.0", "commit": "bbb",
                       "extensionsGallery": {"serviceUrl": "https://fork/v2"}}
        self.path.write_text(json.dumps(new_factory))  # app update reset the file
        ce.write_gallery(self.path, {"serviceUrl": "https://ms"}, dry_run=False)
        backup = json.loads(ce.backup_path(self.path).read_text())
        self.assertEqual(backup["commit"], "bbb")

    def test_restore_is_byte_identical(self) -> None:
        original = self.path.read_bytes()
        ce.write_gallery(self.path, {"serviceUrl": "https://ms"}, dry_run=False)
        self.assertNotEqual(self.path.read_bytes(), original)
        ce.write_gallery(self.path, None, dry_run=False)
        self.assertEqual(self.path.read_bytes(), original)

    def test_crlf_file_restores_byte_identical(self) -> None:
        original = json.dumps(self.factory, indent="\t").replace("\n", "\r\n").encode()
        self.path.write_bytes(original)
        ce.write_gallery(self.path, {"serviceUrl": "https://ms"}, dry_run=False)
        self.assertEqual(ce.backup_path(self.path).read_bytes(), original)
        ce.write_gallery(self.path, None, dry_run=False)
        self.assertEqual(self.path.read_bytes(), original)

    def test_dangling_backup_symlink_fails(self) -> None:
        ce.backup_path(self.path).symlink_to(Path(self._tmp.name) / "nowhere")
        self.assertIsNotNone(ce.write_gallery(self.path, {"serviceUrl": "https://ms"}, dry_run=True))
        self.assertIsNotNone(ce.backup_status(self.path))

    def test_backup_directory_fails_dry_run(self) -> None:
        ce.backup_path(self.path).mkdir()
        self.assertIsNotNone(ce.write_gallery(self.path, {"serviceUrl": "https://ms"}, dry_run=True))
        self.assertIsNotNone(ce.write_gallery(self.path, None, dry_run=True))

    def test_restore_after_app_update_only_drops_backup(self) -> None:
        ce.write_gallery(self.path, {"serviceUrl": "https://ms"}, dry_run=False)
        new_factory = {"version": "2.0", "commit": "bbb",
                       "extensionsGallery": {"serviceUrl": "https://fork/v2"}}
        self.path.write_text(json.dumps(new_factory))
        self.assertIsNone(ce.write_gallery(self.path, None, dry_run=False))
        self.assertEqual(self.read(), new_factory)
        self.assertFalse(ce.backup_path(self.path).exists())

    def test_unreadable_backup_is_not_overwritten(self) -> None:
        ce.backup_path(self.path).write_text("{broken")
        self.assertIsNotNone(ce.write_gallery(self.path, {"serviceUrl": "https://ms"}, dry_run=False))
        self.assertEqual(ce.backup_path(self.path).read_text(), "{broken")

    def _editor(self, key: str, product: Path) -> ce.Editor:
        return ce.Editor(key, key, Path("/x") / key, "." + key, product_json=product)

    def run_gallery(self, editors: dict, targets: list[str]) -> int:
        args = argparse.Namespace(editors=targets, set="vscode", restore=False,
                                  dry_run=True, yes=False)
        with contextlib.redirect_stdout(io.StringIO()):
            return ce.cmd_gallery(args, editors)

    def test_set_vscode_never_patches_vscode_or_an_alias(self) -> None:
        vs = Path(self._tmp.name) / "vscode.json"
        vs.write_text(json.dumps({"extensionsGallery": {
            "serviceUrl": "https://marketplace.visualstudio.com/_apis/public/gallery"}}))
        editors = {"vscode": self._editor("vscode", vs), "alias": self._editor("alias", vs),
                   "vscode-insiders": self._editor("vscode-insiders", self.path)}
        with mock.patch.object(ce, "write_gallery") as write:
            for target in ("vscode", "alias", "vscode-insiders"):
                self.assertEqual(self.run_gallery(editors, [target]), 0)
        write.assert_not_called()

    def test_set_vscode_skips_official_build_by_identity(self) -> None:
        ins = Path(self._tmp.name) / "insiders.json"
        ins.write_text(json.dumps({"applicationName": "code-insiders",
                                   "extensionsGallery": {"serviceUrl": "https://x"}}))
        with mock.patch.object(ce, "write_gallery") as write:
            self.assertEqual(self.run_gallery({"ix": self._editor("ix", ins)}, ["ix"]), 0)
        write.assert_not_called()

    def test_set_dry_run_fails_on_corrupt_backup(self) -> None:
        ce.backup_path(self.path).write_text("{broken")
        self.assertEqual(self.run_gallery({"fork": self._editor("fork", self.path)}, ["fork"]), 1)

    def test_restore_preview_reports_stale_backup(self) -> None:
        ce.write_gallery(self.path, {"serviceUrl": "https://ms"}, dry_run=False)
        self.path.write_text(json.dumps({"commit": "bbb", "extensionsGallery": {"serviceUrl": "v2"}}))
        self.assertTrue(ce.restore_is_stale(self.path))
        args = argparse.Namespace(editors=["fork"], set=None, restore=True, dry_run=True, yes=False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ce.cmd_gallery(args, {"fork": self._editor("fork", self.path)})
        self.assertIn("app updated since --set", out.getvalue())

    def test_preset_ignores_backup_from_older_build(self) -> None:
        ms = "https://marketplace.visualstudio.com/_apis/public/gallery"
        self.path.write_text(json.dumps({"commit": "new", "extensionsGallery": {"serviceUrl": ms}}))
        ce.backup_path(self.path).write_text(json.dumps(
            {"commit": "old", "extensionsGallery": {"serviceUrl": ms + "/old"}}))
        gallery, _ = ce.gallery_preset("vscode", {"vscode": self._editor("vscode", self.path)})
        self.assertEqual(gallery["serviceUrl"], ms)

    def test_preset_reads_backup_when_vscode_was_repointed(self) -> None:
        vs = Path(self._tmp.name) / "product.json"  # self.path doubles as VS Code here
        ms = "https://marketplace.visualstudio.com/_apis/public/gallery"
        self.path.write_text(json.dumps({"commit": "aaa", "extensionsGallery": {"serviceUrl": ms}}))
        ce.write_gallery(vs, {"serviceUrl": "https://open-vsx.org/vscode/gallery"}, dry_run=False)
        gallery, _ = ce.gallery_preset("vscode", {"vscode": self._editor("vscode", vs)})
        self.assertEqual(gallery["serviceUrl"], ms)

    def test_restore_without_backup_fails(self) -> None:
        self.assertIsNotNone(ce.write_gallery(self.path, None, dry_run=True))
        self.assertIsNotNone(ce.backup_status(self.path))


class SyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.src = ce.Editor("src", "Src", Path("/x/src"), ".src")
        self.dst = ce.Editor("dst", "Dst", Path("/x/dst"), ".dst")
        self.editors = {"src": self.src, "dst": self.dst}

    def args(self, **kw) -> argparse.Namespace:
        base = dict(source="src", targets=["dst"], dry_run=False, yes=True, prune=False,
                    clean=False, include=[], exclude=[], include_native=False,
                    pre_release=False, pin_versions=False)
        return argparse.Namespace(**(base | kw))

    def run_sync(self, states: dict, **kw) -> tuple[int, str, list]:
        calls: list = []

        def fake_apply(editor, flag, ext_id, pre, version=""):
            calls.append((editor.key, flag, ext_id, version))
            return []

        out = io.StringIO()
        with mock.patch.object(ce, "inspect", side_effect=lambda e: states[e.key]), \
             mock.patch.object(ce, "_apply", side_effect=fake_apply), \
             mock.patch.object(ce, "_verify_after_sync"), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = ce.cmd_sync(self.args(**kw), self.editors)
        return code, out.getvalue(), calls

    def test_target_cli_failure_is_not_success(self) -> None:
        states = {"src": ce.ExtensionState(self.src, cli_versions={"a.b": "1"}),
                  "dst": ce.ExtensionState(self.dst, cli_ok=False, cli_error="boom")}
        code, out, _ = self.run_sync(states)
        self.assertEqual(code, 1)
        self.assertNotIn("already in sync", out)

    def test_prune_respects_include(self) -> None:
        states = {"src": ce.ExtensionState(self.src, cli_versions={"ms-python.python": "1"}),
                  "dst": ce.ExtensionState(self.dst, cli_versions={"ms-python.old": "1",
                                                                   "some.theme": "1"})}
        _, _, calls = self.run_sync(states, prune=True, include=["ms-python.*"])
        removed = [c[2] for c in calls if c[1] == "--uninstall-extension"]
        self.assertEqual(removed, ["ms-python.old"])

    def test_prune_refused_when_source_cli_fails(self) -> None:
        states = {"src": ce.ExtensionState(self.src, registry={"a.b": {}}, cli_ok=False,
                                           cli_error="boom"),
                  "dst": ce.ExtensionState(self.dst, cli_versions={})}
        with self.assertRaises(SystemExit):
            self.run_sync(states, prune=True)

    def test_pin_versions_passes_source_version(self) -> None:
        states = {"src": ce.ExtensionState(self.src, cli_versions={"a.b": "1.2.3"}),
                  "dst": ce.ExtensionState(self.dst, cli_versions={})}
        _, _, calls = self.run_sync(states, pin_versions=True)
        self.assertEqual(calls, [("dst", "--install-extension", "a.b", "1.2.3")])

    def test_wildcard_prune_keeps_target_native(self) -> None:
        states = {"src": ce.ExtensionState(self.src, cli_versions={"ms-vscode.remote-x": "1"}),
                  "dst": ce.ExtensionState(self.dst, cli_versions={"anysphere.remote-ssh": "1",
                                                                   "old.remote-y": "1"})}
        _, _, calls = self.run_sync(states, prune=True, include=["*remote*"])
        removed = [c[2] for c in calls if c[1] == "--uninstall-extension"]
        self.assertEqual(removed, ["old.remote-y"])

    def test_pin_versions_reinstalls_mismatched_version(self) -> None:
        states = {"src": ce.ExtensionState(self.src, cli_versions={"a.b": "1.0.0"}),
                  "dst": ce.ExtensionState(self.dst, cli_versions={"a.b": "2.0.0"})}
        _, _, calls = self.run_sync(states, pin_versions=True)
        self.assertEqual(calls, [("dst", "--install-extension", "a.b", "1.0.0")])

    def test_pin_without_source_version_fails(self) -> None:
        states = {"src": ce.ExtensionState(self.src, registry={"a.b": {}}, cli_ok=False,
                                           cli_error="boom"),
                  "dst": ce.ExtensionState(self.dst, cli_versions={})}
        code, _, calls = self.run_sync(states, pin_versions=True)
        self.assertEqual((code, calls), (1, []))

    def test_pin_unknown_version_fails_even_if_target_has_it(self) -> None:
        states = {"src": ce.ExtensionState(self.src, registry={"a.b": {}}, cli_ok=False,
                                           cli_error="boom"),
                  "dst": ce.ExtensionState(self.dst, cli_versions={"a.b": "2.0.0"})}
        code, out, calls = self.run_sync(states, pin_versions=True)
        self.assertEqual((code, calls), (1, []))
        self.assertNotIn("already in sync", out)

    def test_pin_with_pre_release_is_rejected(self) -> None:
        with self.assertRaises(SystemExit):
            self.run_sync({}, pin_versions=True, pre_release=True)

    def test_duplicate_targets_are_deduplicated(self) -> None:
        states = {"src": ce.ExtensionState(self.src, cli_versions={"a.b": "1"}),
                  "dst": ce.ExtensionState(self.dst, cli_versions={})}
        _, _, calls = self.run_sync(states, targets=["dst", "dst"])
        self.assertEqual(len(calls), 1)

    def test_clean_runs_when_nothing_to_install(self) -> None:
        states = {"src": ce.ExtensionState(self.src, cli_versions={"a.b": "1"}),
                  "dst": ce.ExtensionState(self.dst, cli_versions={"a.b": "1"})}
        with mock.patch.object(ce, "clean_editor", return_value=(0, 1)) as clean:
            code, _, _ = self.run_sync(states, clean=True)
        clean.assert_called_once()
        self.assertEqual(code, 1)  # cleanup failure reaches the exit code


if __name__ == "__main__":
    unittest.main()
