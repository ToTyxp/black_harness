"""Exercise review checkout isolation and Git path classification."""

from contextlib import contextmanager
import ctypes
import errno
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.test_v9_core_and_guards import RepoFixture, bbx_git, git, git_fence

import bbx_adapters
from bbx_hook_events import classify_bridge_outcome


class CheckoutFenceTests(unittest.TestCase):
    def test_dynamic_route_segments_are_literal(self):
        for route in ("[id]", "[...slug]", "[[...id]]", "[item_id-2]"):
            pattern = f"app/{route}/page.tsx"
            with self.subTest(route=route):
                self.assertTrue(git_fence.match_scope_pattern(pattern, pattern))
                for sibling in ("i", "d", "slug"):
                    self.assertFalse(git_fence.match_scope_pattern(f"app/{sibling}/page.tsx", pattern))
        self.assertTrue(git_fence.match_scope_pattern("packages/api/x.py", "packages/**/[xy].py"))
        self.assertFalse(git_fence.match_scope_pattern("packages/api/z.py", "packages/**/[xy].py"))

    def test_topology_expands_links_before_dotdot_and_rejects_cycles(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "dir").mkdir()
            (root / "dir" / "up").symlink_to("..")
            (root / "escape").symlink_to("dir/up/../outside")
            (root / "absolute").symlink_to(root / "dir")
            (root / "loop").symlink_to("dir/up/loop")
            (root / "reuse").symlink_to("dir/up/dir/up/missing")
            paths = [Path(name) for name in ("escape", "absolute", "loop", "reuse", "dir/up")]
            fd = os.open(root, git_fence.DIRECTORY_NOFOLLOW)
            try:
                with patch.object(Path, "resolve", side_effect=AssertionError("resolver probed filesystem paths")):
                    self.assertEqual(git_fence.checkout_symlink_escapes(fd, paths), set(paths[:3]))
            finally:
                os.close(fd)
            with self.assertRaisesRegex(git_fence.SchemaError, "Checkout symlink leaves the tree"):
                git_fence.check_checkout_symlinks(root)

    def test_topology_stops_when_repeated_expansion_exceeds_native_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / "repeat-0").symlink_to(".")
            for level in range(1, 10):
                previous = f"repeat-{level - 1}"
                (root / f"repeat-{level}").symlink_to(f"{previous}/{previous}")
            with git_fence.open_git_admin_directory(root) as fd:
                self.assertEqual(git_fence.checkout_symlink_escapes(fd, [Path("repeat-9")]), {Path("repeat-9")})


class ReviewSandboxTests(RepoFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(tempfile, "gettempdir", return_value=str(self.root)))

    def sandbox(self):
        return bbx_git.review_cow_sandbox(self.repo, config_dir=self.config)

    def directory(self, name):
        directory = self.repo / name
        directory.mkdir(parents=True)
        return directory

    def test_prunes_pure_ignored_roots_and_preserves_safe_and_mixed_directories(self):
        (self.repo / ".gitignore").write_text("/.cache/\n/.venv/\n/node_modules/\n/mixed/\n")
        for py_cache in (".cache", ".venv"):
            cache = self.directory(f"{py_cache}/nested")
            (cache / "cached.txt").write_text("discard with the entire root")
            (cache / "outside").symlink_to("../../../outside")
        dependencies = self.directory("node_modules/lib")
        (dependencies / "index.js").write_text("dependency")
        (dependencies.parent / "link").symlink_to("lib/index.js")
        (self.directory("node_modules/.task-tmp") / "secret").touch()
        (self.directory("node_modules/.git") / "secret").touch()
        mixed = self.directory("mixed")
        (mixed / "tracked").write_text("tracked")
        git(self.repo, "add", "-f", "mixed/tracked")
        (mixed / "untracked").write_text("retained")
        (mixed / "outside").symlink_to("../../outside")
        with self.assertLogs("bbx_git", level="WARNING") as logs, self.sandbox() as work:
            self.assertFalse((work / ".cache").exists())
            self.assertFalse((work / ".venv").exists())
            self.assertEqual((work / "node_modules/link").read_text(), "dependency")
            self.assertFalse((work / "node_modules/.task-tmp").exists())
            self.assertFalse((work / "node_modules/.git").exists())
            self.assertFalse((work / "mixed/outside").is_symlink())
            self.assertEqual((work / "mixed/tracked").read_text(), "tracked")
            self.assertEqual((work / "mixed/untracked").read_text(), "retained")
        self.assertIn(".cache, .venv, mixed/outside", logs.output[0])
        self.assertFalse(work.parent.exists())

    def test_rejects_tracked_and_unignored_a_entries_before_removing_ignored_links(self):
        (self.repo / ".gitignore").write_text("/cache/\n/ignored-link\n/tracked-link\n")
        cache = self.directory("cache")
        (cache / "bad").symlink_to("../../outside")
        (self.repo / "ignored-link").symlink_to("../outside")
        tracked = self.repo / "tracked-link"
        tracked.symlink_to("ignored-link")
        git(self.repo, "add", "-f", "tracked-link")
        with self.assertRaisesRegex(ValueError, "leaves the tree: tracked-link"), self.sandbox():
            self.fail("review received a tracked alias to an ignored escape")
        git(self.repo, "rm", "-f", "tracked-link")

        alias = self.repo / "alias"
        for target in ("cache/bad", self.repo / "source.txt"):
            with self.subTest(target=target):
                alias.symlink_to(target)
                with self.assertRaisesRegex(ValueError, "leaves the tree: alias"), self.sandbox():
                    self.fail("review received an unignored escape")
                alias.unlink()

    def test_git_check_ignore_fatal_status_aborts_construction(self):
        (self.repo / "bad").symlink_to("../outside")
        actual = bbx_git._review_git_run

        def run(repo, git_dir, *args, **kwargs):
            if args and args[0] == "check-ignore":
                self.assertEqual(args, ("check-ignore", "-z", "--stdin"))
                self.assertEqual(repo.name, "work")
                self.assertTrue((repo / "bad").is_symlink())
                self.assertEqual(kwargs["input"], b"bad\0")
                return subprocess.CompletedProcess(args, 128, b"", b"fatal: invalid\n")
            return actual(repo, git_dir, *args, **kwargs)

        with patch.object(bbx_git, "_review_git_run", side_effect=run):
            with self.assertRaisesRegex(ValueError, r"git check-ignore failed.*128.*invalid"), self.sandbox():
                self.fail("a fatal Git status was treated as an ignore match")

    def other_repo(self, name):
        repo = self.root / name
        repo.mkdir()
        git(repo, "init", "-q", "--template=")
        git(repo, "config", "user.name", "BBX Sol")
        git(repo, "config", "user.email", "sol@bbx.local")
        (repo / ".gitignore").write_text("/ignored-link\n/cache/\n")
        git(repo, "add", ".gitignore")
        git(repo, "commit", "-qm", "filters")
        return repo

    def test_nested_submodules_use_their_own_gitignore_and_index(self):
        inner_repo = self.other_repo("inner")
        outer_repo = self.other_repo("outer")
        file_transport = ("-c", "protocol.file.allow=always")
        git(outer_repo, *file_transport, "submodule", "add", "--quiet", str(inner_repo), "nested/inner")
        git(outer_repo, "commit", "-qm", "nested module")
        git(self.repo, *file_transport, "submodule", "add", "--quiet", str(outer_repo), "modules/outer")
        git(self.repo, *file_transport, "submodule", "update", "--init", "--recursive", "--quiet")
        prefix = Path("modules/outer/nested/inner")
        nested = self.repo / prefix
        (nested / "ignored-link").symlink_to(self.root / "outside")
        (nested / "cache").mkdir()
        (nested / "cache/bad").symlink_to(self.root / "outside")
        with self.assertLogs("bbx_git", level="WARNING"), self.sandbox() as work:
            self.assertTrue((work / prefix / ".gitignore").is_file())
            self.assertFalse((work / prefix / ".git").exists())
            self.assertFalse((work / prefix / "ignored-link").is_symlink())
            self.assertFalse((work / prefix / "cache").exists())

        git(nested, "add", "-f", "ignored-link")
        with self.assertRaisesRegex(ValueError, f"leaves the tree: {prefix}/ignored-link"), self.sandbox():
            self.fail("an ignored but tracked submodule symlink was omitted")

    def test_uninitialized_gitlink_cannot_use_parent_ignore_rules(self):
        (self.repo / ".gitignore").write_text("/module/\n")
        directory = self.directory("module")
        (directory / "bad").symlink_to(self.root / "outside")
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{self.base},module")
        with self.assertRaisesRegex(ValueError, "leaves the tree: module/bad"), self.sandbox():
            self.fail("an uninitialized submodule used its parent's ignore rules")

    def test_clone_unavailability_falls_back_to_the_open_regular_file(self):
        source = self.repo / "source.txt"
        source.chmod(0o751)
        clones = []

        def cross_volume(fd, dst, name, flags):
            clones.append(os.fsdecode(name))
            self.assertTrue(stat.S_ISREG(os.fstat(fd).st_mode))
            self.assertTrue(stat.S_ISDIR(os.fstat(dst).st_mode))
            self.assertEqual(flags, 0)
            ctypes.set_errno(errno.EXDEV)
            return -1

        with patch.object(bbx_git, "_review_clone_function", return_value=cross_volume), self.sandbox() as work:
            copied = work / source.name
            self.assertIn(source.name, clones)
            self.assertEqual(copied.read_bytes(), source.read_bytes())
            self.assertEqual(stat.S_IMODE(copied.stat().st_mode), 0o751)

    @unittest.skipUnless(sys.platform == "darwin", "macOS fclonefileat is required")
    def test_native_clone_uses_file_descriptor_and_keeps_source_independent(self):
        clone = bbx_git._review_clone_function()
        self.assertIsNotNone(clone)
        with patch.object(bbx_git, "_review_clone_function", return_value=clone) as loader, self.sandbox() as work:
            self.assertTrue(loader.called)
            (work / "source.txt").write_text("isolated")
            self.assertEqual((self.repo / "source.txt").read_text(), "pinned content\n")

    def test_fallback_never_reopens_source_after_a_type_change(self):
        source = self.repo / "source.txt"
        dest = self.directory("dest")

        def replaced(fd, dst, name, flags):
            self.assertEqual(os.fstat(fd).st_ino, source.stat().st_ino)
            source.rename(self.repo / "old-source")
            source.mkdir()
            ctypes.set_errno(errno.EXDEV)
            return -1

        with (git_fence.open_git_admin_directory(self.repo) as src,
              git_fence.open_git_admin_directory(dest) as dst,
              patch.object(bbx_git, "_review_clone_function", return_value=replaced)):
            with self.assertRaisesRegex(ValueError, "Source entry changed.*source.txt"):
                bbx_git._copy_review_file(src, dst, source.name, source.stat(), source.name)
        self.assertEqual((dest / source.name).read_text(), "pinned content\n")

    def test_refuses_symlinked_managed_git_objects_index_and_shallow(self):
        for name in ("objects", "index", "shallow"):
            with self.subTest(name=name):
                original = self.repo / ".git" / name
                moved = self.root / name
                existed = original.exists()
                if existed:
                    original.rename(moved)
                else:
                    moved.touch()
                original.symlink_to(moved)
                with self.assertRaises((OSError, ValueError)), self.sandbox():
                    self.fail(f"review used symlinked Git {name}")
                original.unlink()
                if existed:
                    moved.rename(original)

    def test_does_not_use_exclude_from_a_symlinked_info_directory(self):
        outside = self.root / "outside-info"
        outside.mkdir()
        (outside / "exclude").write_text("/bad\n")
        info = self.repo / ".git/info"
        if info.exists():
            info.rmdir()
        info.symlink_to(outside)
        (self.repo / "bad").symlink_to("../outside")
        with self.assertRaisesRegex(ValueError, "leaves the tree: bad"), self.sandbox():
            self.fail("an external Git exclude file hid a non-ignored escape")

    def test_preserves_linked_worktree_split_index_and_shallow_history(self):
        git(self.repo, "commit", "--allow-empty", "-qm", "second commit")
        shallow = self.root / "shallow-repo"
        git(self.repo, "clone", "--quiet", "--no-local", "--depth=1", str(self.repo), str(shallow))
        linked = self.root / "linked"
        git(shallow, "worktree", "add", "-qb", "review", str(linked))
        (linked / "source.txt").write_text("staged edit\n")
        git(linked, "add", "source.txt")
        git(linked, "update-index", "--split-index")
        self.assertTrue(git(linked, "rev-parse", "--shared-index-path"))
        with bbx_git.review_cow_sandbox(linked, config_dir=self.config) as work:
            self.assertEqual(git(work, "show", ":source.txt"), "staged edit")
            self.assertEqual(git(work, "rev-parse", "--is-shallow-repository"), "true")
            self.assertEqual(git(work, "rev-list", "--count", "HEAD"), "1")

    def test_cleanup_repairs_read_only_directories_without_following_symlinks(self):
        outside = self.root / "outside-dir"
        outside.mkdir(mode=0o500)
        self.addCleanup(outside.chmod, 0o700)
        with self.sandbox() as work:
            probe = work / "new/read-only"
            probe.mkdir(parents=True)
            (probe / "link").symlink_to(outside)
            (probe / "retained").touch()
            probe.chmod(0o500)
            probe.parent.chmod(0o500)
        self.assertFalse(work.parent.exists())
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o500)

    def test_build_error_survives_cleanup_error(self):
        with (patch.object(bbx_git, "_build_review_checkout", side_effect=ValueError("build failed")),
              patch.object(bbx_git, "_remove_review_sandbox", side_effect=OSError("cleanup failed")),
              self.assertLogs("bbx_git", level="WARNING") as logs):
            with self.assertRaisesRegex(ValueError, "^build failed$"), self.sandbox():
                self.fail("review received a failed build")
        self.assertIn("Review sandbox cleanup failed", logs.output[0])


class ReviewAdapterTests(RepoFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(bbx_adapters, "_codex_executable", return_value="/usr/bin/true"))
        self.enterContext(patch.object(bbx_adapters, "_proxy_preflight", return_value={}))
        self.enterContext(patch.object(bbx_adapters, "prepare_home", return_value=self.config))
        self.record = self.enterContext(patch.object(bbx_adapters, "record", return_value="local-event"))
        self.request = bbx_adapters.TurnRequest("codex", "reviewer", str(self.repo), str(self.repo), "Review")

    def test_build_failure_uses_exit_70_and_compacts_preflight_detail(self):
        with (patch.object(bbx_git, "_build_review_checkout", side_effect=ValueError("invalid\n  link\x00")),
              patch.object(bbx_adapters, "_dispatch_codex") as dispatch):
            result = bbx_adapters._codex_turn(self.request, worker=False)
        dispatch.assert_not_called()
        self.assertFalse(result.ok)
        self.assertEqual((result.exit_code, result.phase, result.reason), (70, "preflight", "review_sandbox_failed"))
        self.assertEqual(result.preflight_event_id, "local-event")
        self.assertEqual(classify_bridge_outcome(result.exit_code), (True, "GATE_NONZERO_EXIT"))
        self.record.assert_called_once()
        self.assertEqual(self.record.call_args.kwargs["raw_diag"], "review_sandbox_failed: invalid link")

    def test_cleanup_failure_keeps_successful_review_text_and_session(self):
        @contextmanager
        def sandbox(*args, **kwargs):
            yield self.root
            raise OSError("cannot\n remove directory")

        review = bbx_adapters.TurnResult(True, 0, "codex", "a-review-session", raw_text="Review complete")
        with (patch.object(bbx_adapters, "review_cow_sandbox", sandbox),
              patch.object(bbx_adapters, "_dispatch_codex", return_value=(review, "rollout", None))):
            result = bbx_adapters._codex_turn(self.request, worker=False)
        self.assertIs(result, review)
        self.assertTrue(result.ok)
        self.assertEqual((result.raw_text, result.session_id, result.phase), ("Review complete", "a-review-session", "turn"))
        self.assertIsNone(result.preflight_event_id)
        failure, success = self.record.call_args_list
        self.assertEqual(failure.args[1], 70)
        self.assertEqual(failure.kwargs["raw_diag"], "review_sandbox_cleanup_failed: cannot remove directory")
        self.assertEqual(success.args[1], 0)
