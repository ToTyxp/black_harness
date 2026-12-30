"""Black-box tests for project-local Codex hook installation."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from assembly.codex_project import _manage, is_enabled
from contracts.primitives import atomic_io
from tests.assembly.fixtures import git, init_repo

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/codex-mode.py"


class CodexModeInstallTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.repo = self.root / "使用 BBX's repo"
        init_repo(self.repo)
        self.hooks = self.repo / ".codex/hooks.json"
        self.exclude = self.repo / ".git/info/exclude"
        self.releases = self.root / "test releases"
        self.current = self.releases / "current"
        snap = self.releases / "example"
        self.entry = snap / "bbx-runtime/assembly/codex_hook.py"
        prompt = snap / "bbx-conductor/prompts/CODEX.md"
        for path in self.entry, prompt:
            path.parent.mkdir(parents=True)
            path.write_text("# fixture\n")
            path.chmod(0o444)
        self.current.symlink_to(snap)

    def run_mode(self, action, *, repo=None, error=None):
        proc = subprocess.run(
            [sys.executable, "-B", SCRIPT, action, repo or self.repo],
            capture_output=True, text=True, timeout=10,
            env={**os.environ, "BBX_RELEASES_DIR": str(self.releases), "HOME": str(self.root)},
        )
        if error:
            self.assertEqual(proc.returncode, 1, proc.stdout)
            self.assertIn(error, json.loads(proc.stderr)["error"])
            return
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def fail_enable_sync(self, target, *, concurrent=None):
        sync = atomic_io.sync_directory
        failed = False

        def fail_once(directory):
            nonlocal failed
            if directory == target.parent and not failed:
                failed = True
                self.assertTrue(target.is_file())
                if concurrent is not None:
                    target.write_bytes(concurrent)
                raise OSError("directory sync failed")
            sync(directory)

        with patch.dict(os.environ, BBX_RELEASES_DIR=str(self.releases)):
            with patch.object(atomic_io, "sync_directory", fail_once), self.assertRaisesRegex(OSError, "directory sync"):
                _manage(self.repo, self.repo / ".git", "enable")

    def test_git_environment_cannot_redirect_installation(self):
        other = self.root / "other"
        init_repo(other)
        with patch.dict(os.environ, GIT_DIR=str(other / ".git"), GIT_WORK_TREE=str(other)):
            self.assertTrue(self.run_mode("enable")["changed"])
        self.assertTrue(is_enabled(self.repo, self.current))
        self.assertFalse((other / ".codex/hooks.json").exists())

    def test_directory_sync_failure_unwinds_both_files(self):
        self.exclude.parent.mkdir(exist_ok=True)
        original = b"# local rules"
        for target in self.exclude, self.hooks:
            with self.subTest(target=target):
                self.exclude.write_bytes(original)
                self.fail_enable_sync(target)
                self.assertFalse(self.hooks.exists())
                self.assertEqual(self.exclude.read_bytes(), original)

    def test_directory_sync_failure_restores_existing_hooks(self):
        self.hooks.parent.mkdir()
        original = b'{"description": "mine"}'
        self.hooks.write_bytes(original)
        self.fail_enable_sync(self.hooks)
        self.assertEqual(self.hooks.read_bytes(), original)
        self.assertFalse(self.exclude.exists())

    def test_concurrent_hook_edit_stays_ignored_after_sync_failure(self):
        edited = b'{"description": "concurrent"}'
        self.fail_enable_sync(self.hooks, concurrent=edited)
        self.assertEqual(self.hooks.read_bytes(), edited)
        self.assertEqual(git(self.repo, "status", "--porcelain").stdout, "")

    def test_invalid_json_is_never_rewritten(self):
        self.hooks.parent.mkdir()
        for raw, error in ((b'{"hooks":{},"hooks":{}}', "Duplicate JSON key"),
                           (b'{"extra":1e999}', "Non-finite")):
            with self.subTest(raw=raw):
                self.hooks.write_bytes(raw)
                self.run_mode("enable", error=error)
                self.assertEqual(self.hooks.read_bytes(), raw)

    def test_clean_checkout_uses_current_and_unwinds_without_touching_trust(self):
        self.exclude.parent.mkdir(exist_ok=True)
        original = b"# original comment without a newline"
        self.exclude.write_bytes(original)
        self.assertFalse(self.run_mode("status")["enabled"])
        self.assertFalse(self.hooks.parent.exists())
        self.assertFalse(is_enabled(self.repo, self.current))
        enabled = self.run_mode("enable")
        self.assertTrue(enabled["changed"])
        self.assertTrue(is_enabled(self.repo, self.current))
        self.assertFalse(is_enabled(self.repo, self.current.resolve()))
        other = self.root / "other"
        init_repo(other)
        (other / ".codex").mkdir()
        (other / ".codex/hooks.json").write_bytes(self.hooks.read_bytes())
        self.assertFalse(is_enabled(other, self.current))
        self.assertIn("/hooks", enabled["trust"])
        installed = self.hooks.read_bytes()
        hooks = json.loads(installed)["hooks"]
        self.assertEqual(set(hooks), {"SessionStart", "PreToolUse"})
        for event, rows in hooks.items():
            group, = rows
            item, = group["hooks"]
            self.assertEqual(shlex.split(item["command"]), [
                "python3", "-B", str(self.current / "bbx-runtime/assembly/codex_hook.py"),
                "--event", event, "--repo", str(self.repo),
            ])
        for source in ("startup", "resume", "clear", "compact", "fork"):
            self.assertRegex(source, hooks["SessionStart"][0]["matcher"])
        self.assertNotIn("matcher", hooks["PreToolUse"][0])
        self.assertFalse(self.run_mode("enable")["changed"])
        self.assertEqual(self.hooks.read_bytes(), installed)
        self.assertEqual(git(self.repo, "status", "--porcelain").stdout, "")
        self.assertFalse((self.root / ".codex").exists())
        self.assertFalse((self.repo / ".codex/config.toml").exists())
        self.current.unlink()
        self.assertFalse(self.run_mode("status")["release_ready"])
        self.assertFalse(self.run_mode("disable")["enabled"])
        self.assertFalse(self.run_mode("disable")["changed"])
        self.assertFalse(self.hooks.exists())
        self.assertEqual(self.exclude.read_bytes(), original)

    def test_exclude_round_trip_preserves_user_rule_boundaries(self):
        self.exclude.parent.mkdir(exist_ok=True)
        for original, appended, expected in (
            (b"first", b"", b"first"),
            (b"first\n", b"", b"first\n"),
            (b"first\r\n", b"", b"first\r\n"),
            (b"first", b"second\n", b"first\nsecond\n"),
            (b"first\n", b"second\n", b"first\nsecond\n"),
            (b"first", b"\nsecond", b"first\nsecond"),
            (b"", b"second\n", b"second\n"),
            (None, b"", None),
            (None, b"second\n", b"second\n"),
        ):
            with self.subTest(original=original, appended=appended):
                if original is None:
                    self.exclude.unlink(missing_ok=True)
                else:
                    self.exclude.write_bytes(original)
                for addition in (appended, b""):
                    self.assertTrue(self.run_mode("enable")["changed"])
                    if addition:
                        with self.exclude.open("ab") as stream:
                            stream.write(addition)
                    self.assertTrue(self.run_mode("disable")["changed"])
                    if expected is None:
                        self.assertFalse(self.exclude.exists())
                    else:
                        self.assertEqual(self.exclude.read_bytes(), expected)

    def test_orphan_exclude_converges_on_enable_and_disable(self):
        self.run_mode("enable")
        self.hooks.unlink()
        self.assertTrue(self.run_mode("enable")["changed"])
        self.assertFalse(self.run_mode("enable")["changed"])
        self.hooks.unlink()
        self.assertTrue(self.run_mode("disable")["changed"])
        self.assertFalse(self.exclude.exists() or self.hooks.exists())
        self.assertFalse(self.run_mode("disable")["changed"])

    def test_enable_rewrites_moved_checkout(self):
        self.run_mode("enable")
        moved = self.repo.rename(self.root / "Moved")
        self.assertTrue(self.run_mode("enable", repo=moved)["changed"])
        self.assertTrue(is_enabled(moved, self.current))
        self.assertFalse(self.run_mode("enable", repo=moved)["changed"])

    def test_case_alias_uses_primary_spelling(self):
        alias = self.repo.with_name(self.repo.name.lower())
        if not alias.exists():
            self.skipTest("Case-sensitive filesystem")
        for action in ("enable", "status", "disable"):
            self.assertEqual(self.run_mode(action, repo=alias)["repo"], str(self.repo))

    def test_separate_git_directory_is_not_a_primary_checkout(self):
        separate = self.root / "separate"
        git(self.repo, "init", "--separate-git-dir", str(separate))
        self.run_mode("enable", error="primary")
        self.assertFalse(self.hooks.exists())

    def test_enable_repairs_stale_pair_and_missing_exclude(self):
        self.run_mode("enable")
        original = self.hooks.read_bytes()
        config = json.loads(original)
        for rows in config["hooks"].values():
            item = rows[0]["hooks"][0]
            item["timeout"] = 1
            item["command"] = item["command"].replace("/current/", "/previous/")
        self.hooks.write_text(json.dumps(config))
        self.exclude.unlink()
        self.assertTrue(self.run_mode("enable")["changed"])
        self.assertEqual(self.hooks.read_bytes(), original)
        self.assertEqual(git(self.repo, "status", "--porcelain").stdout, "")
        self.assertFalse(self.run_mode("enable")["changed"])

    def test_existing_configuration_and_later_additions_survive(self):
        self.hooks.parent.mkdir()
        group = {"matcher": "Bash", "hooks": [{"type": "command", "command": "true"}]}
        original = {"description": "mine", "hooks": {"PreToolUse": [group]}}
        self.hooks.write_text(json.dumps(original))
        self.run_mode("enable")
        obj = json.loads(self.hooks.read_bytes())
        self.assertEqual(git(self.repo, "status", "--porcelain").stdout, "")
        self.assertEqual(obj["hooks"]["PreToolUse"][0], group)
        obj["hooks"]["Stop"] = [group]
        self.hooks.write_text(json.dumps(obj))
        self.run_mode("disable")
        original["hooks"]["Stop"] = [group]
        self.assertEqual(json.loads(self.hooks.read_bytes()), original)
        self.assertFalse(self.exclude.exists())

    def test_ambiguous_configuration_and_tracked_file_are_untouched(self):
        self.hooks.parent.mkdir()
        for bad, message in (("broken", "Expecting"), ('{"hooks":1}', "Invalid"),
                             ('{"hooks":{},"hooks":{}}', "Duplicate")):
            self.hooks.write_text(bad)
            self.run_mode("enable", error=message)
            self.assertEqual(self.hooks.read_text(), bad)
        self.hooks.write_text("{}")
        git(self.repo, "add", "-f", ".codex/hooks.json")
        self.run_mode("enable", error="tracked")
        self.assertEqual(self.hooks.read_text(), "{}")
        self.assertFalse(self.exclude.exists())

    def test_conflicting_hook_is_never_removed_or_duplicated(self):
        self.run_mode("enable")
        obj = json.loads(self.hooks.read_bytes())
        obj["hooks"]["PreToolUse"][0]["matcher"] = "unexpected"
        changed = json.dumps(obj)
        self.hooks.write_text(changed)
        self.assertFalse(is_enabled(self.repo, self.current))
        for action in "enable", "disable":
            self.run_mode(action, error="Conflicting")
            self.assertEqual(self.hooks.read_text(), changed)

    def test_missing_release_bad_target_and_ignore_conflict(self):
        self.entry.chmod(0o644)
        self.run_mode("enable", error="read-only")
        self.entry.chmod(0o444)
        self.hooks.parent.mkdir()
        self.run_mode("enable", repo=self.hooks.parent, error="primary")
        self.hooks.symlink_to(self.root / "user-config")
        self.run_mode("enable", error="symlink")
        self.hooks.unlink()
        (self.repo / ".gitignore").write_text("!/.codex/hooks.json\n")
        self.run_mode("enable", error="expose")
        self.assertFalse(self.hooks.exists())
        self.assertFalse(self.exclude.exists())

    def test_missing_guard_is_rejected_and_empty_original_exclude_is_restored(self):
        self.exclude.parent.mkdir(exist_ok=True)
        self.exclude.write_bytes(b"")
        self.run_mode("enable")
        before = self.hooks.read_bytes()
        obj = json.loads(before)
        del obj["hooks"]["PreToolUse"]
        self.hooks.write_text(json.dumps(obj))
        self.assertFalse(is_enabled(self.repo, self.current))
        self.run_mode("enable", error="Incomplete")
        self.hooks.write_bytes(before)
        self.run_mode("disable")
        self.assertEqual(self.exclude.read_bytes(), b"")
