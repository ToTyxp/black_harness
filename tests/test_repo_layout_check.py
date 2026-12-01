"""Exercise the layout gate against Git working trees and exported snapshots."""

import json
import os
import sys

from tests.test_repo_hygiene import ROOT, RepositoryTest


NO_GIT = {**os.environ, "PATH": ""}


class LayoutTest(RepositoryTest):
    def findings(self, *args, status=1, env=None):
        result = self.gate("check_repo_layout", "--json", *args, env=env)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["ok"], status == 0)
        return {item["path"]: item["code"] for item in report["findings"]}


class RepoLayoutTests(LayoutTest):
    def setUp(self):
        super().setUp()
        self.init_git()

    def test_default_layout_allows_standard_entries_and_rejects_visible_root_clutter(self):
        self.write("docs/architecture.md", "")
        self.write("pyproject.toml", "")
        self.write("package.json", "{}")
        (self.repo / "src").mkdir()
        self.write(".gitignore", "/ignored/\n/saved.log\n")
        self.write("ignored/probe.py", "")
        self.write("saved.log", "")

        script = ROOT / "plugin/scripts/hygiene_checks/check_repo_layout.py"
        result = self.command(sys.executable, "-B", script, "--json", "--root", self.repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout), {"ok": True, "findings": []})

        self.write("probe.py", "")
        self.write(":(glob)probe.py", "")
        (self.repo / "misc").mkdir()
        self.git("add", "-f", "saved.log")
        self.assertEqual(self.findings(), {
            ":(glob)probe.py": "unregistered-root-entry",
            "misc": "unregistered-root-entry",
            "probe.py": "unregistered-root-entry",
            "saved.log": "unregistered-root-entry",
        })
        self.assert_finding(self.gate("check_repo_layout"), "probe.py", 1, "repo-layout", "move it")

    def test_config_replaces_and_extends_allowlists_and_can_forbid_allowed_names(self):
        self.write("docs/guide.md", "")
        self.write("modules/example.py", "")
        self.write("public/index.html", "")
        for name in ("README.md", "project.rules", "legacy.log"):
            self.write(name, "")
        self.write_json("repo-layout.json", {
            "allowed_top_dirs": ["docs", "config"],
            "extra_top_dirs": ["modules"],
            "allowed_top_files": ["README.md", "legacy.log", "repo-layout.json"],
            "extra_top_files": ["project.rules"],
            "forbidden_root_globs": ["legacy.*"],
        })
        self.assertEqual(self.findings(), {
            "legacy.log": "forbidden-root-path",
            "public": "unregistered-root-entry",
        })

        self.write_json("config/layout.json", {
            "extra_top_dirs": ["modules"],
            "extra_top_files": ["project.rules", "legacy.log"],
        })
        self.assertEqual(self.findings("--config", "config/layout.json", status=0), {})

    def test_bad_config_and_missing_explicit_config_are_reported(self):
        self.assertEqual(self.findings("--config", "missing.json", status=2), {".": "check-error"})
        for content in (
            "[]",
            '{"extra_top_dirs": "docs"}',
            '{"extra_top_files": ["nested/file"]}',
            '{"allow_ignored_escaping_dirs": ["../outside"]}',
            '{"allowed_top_dirs": [], "allowed_top_dirs": []}',
            '{"unknown": []}',
        ):
            with self.subTest(content=content):
                self.write("repo-layout.json", content)
                self.assertEqual(self.findings(status=2), {".": "check-error"})

    def test_escaping_links_are_errors_when_visible_or_tracked_even_under_an_ignore_rule(self):
        self.write("src/target", "")
        (self.repo / "src/internal").symlink_to("target")
        (self.repo / "src/internal-absolute").symlink_to(self.repo / "src/target")
        (self.repo / "src/internal-chain").symlink_to("internal")
        (self.repo / "src/loop").symlink_to("loop")
        self.assertEqual(self.findings(status=0), {})

        self.write(".gitignore", "/src/tracked\n")
        outside = self.repo.with_name("repo-cache")
        (self.repo / "src/tracked").symlink_to(outside)
        (self.repo / "src/line\nbreak").symlink_to("../../repo-cache")
        (self.repo / "src/escapes-via-tracked").symlink_to("tracked/missing")
        self.git("add", "-f", "src/tracked")
        self.assertEqual(self.findings(), {
            "src/escapes-via-tracked": "escaping-symlink",
            "src/line\nbreak": "escaping-symlink",
            "src/tracked": "escaping-symlink",
        })

    def test_tracked_paths_detect_an_escaping_replacement_for_a_directory(self):
        tracked = self.write("src/subdir/module.py", "")
        self.git("add", "src")
        tracked.unlink()
        tracked.parent.rmdir()
        tracked.parent.symlink_to(self.repo.parent)
        self.assertEqual(self.findings(), {"src/subdir": "escaping-symlink"})

    def test_ignored_directory_escape_waivers_are_scoped_to_ignored_subtrees(self):
        self.write(".gitignore", "/.cache/\n/.venv/\n/docs/stash/\n")
        self.write("src/target", "")
        self.write("docs/stash/clean", "")
        for directory in (".cache/pnpm/store", ".venv/bin"):
            (self.repo / directory).mkdir(parents=True)
            (self.repo / directory / "linked").symlink_to(self.repo.parent)
            (self.repo / directory / "inside").symlink_to(self.repo / "src/target")

        self.assertEqual(self.findings(), {
            ".cache": "ignored-directory-escapes",
            ".venv": "ignored-directory-escapes",
        })
        result = self.gate("check_repo_layout")
        self.assertIn(".cache/pnpm/store/linked", result.stdout)
        self.assertIn("configure package-manager caches outside the working tree", result.stdout)

        self.write_json("repo-layout.json", {"allow_ignored_escaping_dirs": [".cache/pnpm"]})
        self.assertEqual(self.findings(), {".venv": "ignored-directory-escapes"})
        self.write_json("repo-layout.json", {"allow_ignored_escaping_dirs": [".cache/pnpm", ".venv"]})
        self.assertEqual(self.findings(status=0), {})

        self.git("add", "-f", ".cache/pnpm/store/linked")
        self.assertIn((".cache/pnpm/store/linked", "escaping-symlink"), self.findings().items())

    def test_local_memos_and_temp_paths_require_repo_local_ignores_and_remain_untracked(self):
        for name in ("TODO.md", "IDEAS.md", "LEARNINGS.md"):
            self.write(name, "local note\n")
        (self.repo / "tmp").mkdir()
        self.write(".task-tmp/probe.txt", "")
        self.write_json("repo-layout.json", {
            "extra_top_files": ["TODO.md", "IDEAS.md", "LEARNINGS.md"],
            "extra_top_dirs": ["tmp", ".task-tmp"],
        })
        global_ignore = self.write(".git/global-ignore", "/TODO.md\n")
        self.git("config", "core.excludesFile", str(global_ignore))
        self.assertEqual(self.findings(), dict.fromkeys(
            (".task-tmp", "tmp", "TODO.md", "IDEAS.md", "LEARNINGS.md"), "unisolated-local-path",
        ))

        self.write(".git/info/exclude", "/IDEAS.md\n/LEARNINGS.md\n/.task-tmp/\n")
        self.write(".gitignore", "/TODO.md\n/tmp/\n")
        self.assertEqual(self.findings(status=0), {})
        self.git("add", "-f", "TODO.md", ".task-tmp/probe.txt")
        self.assertEqual(self.findings(), {
            ".task-tmp": "unisolated-local-path",
            "TODO.md": "unisolated-local-path",
        })

    def test_check_accepts_linked_worktree_metadata(self):
        self.commit()
        worktree = self.repo.parent / "linked"
        self.git("worktree", "add", "-b", "linked", worktree)
        result = self.gate("check_repo_layout", "--root", worktree, "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class SnapshotLayoutTests(LayoutTest):
    def test_checks_default_and_custom_layout_without_git(self):
        self.write("AGENTS.md", "")
        self.write("docs/architecture.md", "")
        self.write("src/example.py", "")
        for name in ("TODO.md", "IDEAS.md", "LEARNINGS.md"):
            self.write(name, "local note\n")
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")
        (self.repo / "src/docs").symlink_to("../docs")
        (self.repo / "src/loop").symlink_to("loop")
        self.assertEqual(self.findings(status=0, env=NO_GIT), {})

        self.write("modules/example.py", "")
        self.write("project.rules", "")
        self.write_json("repo-layout.json", {
            "allowed_top_dirs": ["docs", "src"],
            "extra_top_dirs": ["modules"],
            "allowed_top_files": ["AGENTS.md", "CLAUDE.md", "repo-layout.json"],
            "extra_top_files": ["project.rules"],
        })
        self.assertEqual(self.findings(status=0, env=NO_GIT), {})

    def test_reports_forbidden_entries_temp_paths_and_all_escaping_links_without_git(self):
        self.write(".gitignore", "/tmp/\n/.tmp/\n/.task-tmp/\n/probe.py\n/src/cache/\n")
        self.write("probe.py", "")
        self.write("TODO.md", "")
        self.write("IDEAS.md", "")
        self.write("LEARNINGS.md", "")
        self.write("local.log", "")
        for name in ("tmp", ".tmp", ".task-tmp", "misc"):
            (self.repo / name).mkdir()
        self.write("src/cache/data", "")
        self.write("src/deep/data", "")
        outside = self.repo.parent / "external"
        outside.mkdir()
        (outside / "another-link").symlink_to(self.repo.parent / "missing")
        (self.repo / "src/cache/link").symlink_to(outside)
        (self.repo / "src/deep/link").symlink_to("../../../external")
        (self.repo / "src/indirect").symlink_to("cache/link/another-link")
        self.write_json("repo-layout.json", {
            "extra_top_dirs": ["tmp", ".tmp", ".task-tmp"],
            "extra_top_files": ["local.log"],
            "forbidden_root_globs": ["TODO.md", "*.log"],
            "allow_ignored_escaping_dirs": ["src/cache"],
        })

        self.assertEqual(self.findings(env=NO_GIT), {
            ".task-tmp": "unisolated-local-path",
            ".tmp": "unisolated-local-path",
            "TODO.md": "forbidden-root-path",
            "local.log": "forbidden-root-path",
            "misc": "unregistered-root-entry",
            "probe.py": "unregistered-root-entry",
            "src/cache/link": "escaping-symlink",
            "src/deep/link": "escaping-symlink",
            "src/indirect": "escaping-symlink",
            "tmp": "unisolated-local-path",
        })

    def test_rejects_invalid_dot_git_metadata(self):
        metadata = self.write(".git", "invalid Git metadata\n")
        self.assertEqual(self.findings(status=2), {".": "check-error"})
        metadata.unlink()
        metadata.mkdir()
        self.assertEqual(self.findings(status=2), {".": "check-error"})
        metadata.rmdir()
        metadata.symlink_to("missing-git-dir")
        self.assertEqual(self.findings(status=2), {".": "check-error"})

    def test_requires_a_root_directory(self):
        file = self.write("README.md", "")
        for root in (file, self.repo / "missing"):
            with self.subTest(root=root):
                self.assertEqual(self.findings("--root", root, status=2, env=NO_GIT), {".": "check-error"})
