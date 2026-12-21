"""Exercise affected test routing in small Git repositories and exported snapshots."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import route_affected_tests as router
from scripts.checks import check_docs_and_notes
from tests.assembly.fixtures import git, init_repo


class RoutingTests(unittest.TestCase):
    def setUp(self):
        repo = tempfile.TemporaryDirectory()
        self.addCleanup(repo.cleanup)
        self.root = Path(repo.name)
        self.base = init_repo(self.root, {
            ".gitignore": "ignored.tmp\n",
            "README.md": "Initial content\n",
        })

    def git(self, *args):
        return git(self.root, *args).stdout.strip()

    def write(self, path, content="fixture\n"):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "--no-gpg-sign", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def test_collects_all_four_git_sources_and_rename_endpoints(self):
        archived_note = ".agents/notes/archived/move me.md"
        self.write(archived_note)
        self.write("tests/contracts/test_deleted.py")
        base = self.commit("rename and deletion sources")
        self.git("checkout", "-qb", "feature")
        self.write("docs/committed.md")
        self.commit("committed docs")
        (self.root / "scripts").mkdir()
        self.git("mv", archived_note, "scripts/renamed\nfile.py")
        (self.root / "tests/contracts/test_deleted.py").unlink()
        self.write("docs/untracked.md")
        self.write("ignored.tmp")

        route = router.route_changes(self.root)

        self.assertEqual(route.base_sha, base)
        self.assertEqual(route.paths, (
            archived_note, "docs/committed.md", "docs/untracked.md",
            "scripts/renamed\nfile.py", "tests/contracts/test_deleted.py",
        ))
        self.assertEqual(route.tier, "release-full")
        self.assertTrue(route.history)
        self.assertIn("deleted", route.reason)

    def test_docs_and_local_notes_only(self):
        self.write(".agents/notes/proposed/a.md")
        self.write("docs/postmortem/a.md")
        self.write("README.md", "Updated\n")
        self.write("AGENTS.md")
        self.write("TODO.md")
        route = router.route_changes(self.root, self.base)
        self.assertEqual(route.tier, "docs-only")
        self.assertFalse(route.history)
        self.assertFalse(route.modules)

    def test_archived_note_edit_routes_to_history_without_tests(self):
        archive = ".agents/notes/archived/a.md"
        self.write(archive)
        base = self.commit("archive note")
        self.write(archive, "Modified archive\n")

        route = router.route_changes(self.root, base)

        self.assertEqual((route.tier, route.paths), ("docs-only", (archive,)))
        self.assertTrue(route.history)

    def test_history_accepts_uppercase_base_sha(self):
        archive = ".agents/notes/archived/a.md"
        self.write(archive)
        base = self.commit("archive note").upper()
        args = ["--root", str(self.root), "--mode", "history", "--base-sha", base]

        output = StringIO()
        with redirect_stdout(output):
            result = check_docs_and_notes.main(args)
        self.assertEqual(result, 0, output.getvalue())

        self.write(archive, "Modified archive\n")
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(check_docs_and_notes.main(args), 1)
        self.assertIn("existing archive entry was changed or removed", output.getvalue())

    def test_execution_boxes_route_to_contracts_and_all_core_assembly_tests(self):
        cases = (
            ("worktree_occ", "_delivery.py", ("test_occ_verifier", "test_codex_runner", "test_occ_plan_tree",
                                               "test_port_conformance")),
            ("review_engine", "engine.py", ("test_review_engine", "test_port_conformance")),
            ("codex_runner", "runner.py", ("test_codex_runner", "test_codex_protocol_schema", "test_port_conformance")),
            ("security_guard", "host_guard.py", ("test_security_guard",)),
            ("agy_relay", "__init__.py", ("test_agy_relay",)),
        )
        for box, _, _ in cases:
            for name in router.BOX_TESTS[box][0]:
                self.write(f"tests/contracts/{name}.py")
        for name in router.CORE_ASSEMBLY:
            self.write(f"tests/assembly/{name}.py")
        base = self.commit("test consumers")

        for box, filename, contracts in cases:
            path = f"boxes/{box}/{filename}"
            with self.subTest(path=path):
                self.write(path)
                route = router.route_changes(self.root, base)
                (self.root / path).unlink()
                self.assertEqual((route.tier, route.paths), ("box-local", (path,)))
                for name in contracts:
                    self.assertIn(f"tests.contracts.{name}", route.modules)
                self.assertIn("tests.contracts.test_cleanroom_fences", route.modules)
                self.assertIn("tests.assembly.test_handoff_integrity_scenarios", route.modules)
                self.assertIn("tests.assembly.test_wave1c_guard_scenarios", route.modules)
                self.assertIn("tests.assembly.test_wave_a_plan_tree_review2", route.modules)
                self.assertCountEqual(
                    [module for module in route.modules if module.startswith("tests.assembly.")],
                    [f"tests.assembly.{name}" for name in router.CORE_ASSEMBLY],
                )

    def test_observer_routes_to_node_and_assembly_contract(self):
        self.write(router.OBSERVER_TEST)
        base = self.commit("observer consumer")
        self.write("bbx-observer/reader.mjs")
        self.write("bbx-observer/tests/reader.test.mjs")
        route = router.route_changes(self.root, base)
        self.assertEqual(route.tier, "box-local")
        self.assertEqual(route.modules, ("tests.assembly.test_observer_subproject",))
        with patch.object(router.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertEqual(router.run_route(self.root, route), 0)
        node, assembly = run.call_args_list
        self.assertEqual(node.args[0], ["node", "--test", str(self.root / "bbx-observer/tests/reader.test.mjs")])
        self.assertIn(route.modules[0], assembly.args[0])
        with patch.object(router.subprocess, "run") as run:
            run.return_value.returncode = 1
            self.assertEqual(router.run_route(self.root, route), 1)
            run.assert_called_once()
        (self.root / router.OBSERVER_TEST).unlink()
        with redirect_stderr(StringIO()) as errors, patch.object(router.subprocess, "run") as run:
            self.assertEqual(router.run_route(self.root, route), 1)
            self.assertIn(router.OBSERVER_TEST, errors.getvalue())
            run.assert_not_called()

    def test_handoff_routes_for_conductor_and_ledger(self):
        for box, filename in (
            ("conductor", "prompts/CODE_REVIEW_PROMPT.md"),
            ("fact_ledger", "ledger.py"),
        ):
            with self.subTest(box=box):
                for directory, names in zip(router.TEST_DIRECTORIES, router.BOX_TESTS[box]):
                    for name in names:
                        self.write(f"{directory}/{name}.py")
                route = router._select_route(self.root, self.base, (f"boxes/{box}/{filename}",), set())
                self.assertEqual(route.tier, "box-local")
                self.assertIn("tests.contracts.test_cleanroom_fences", route.modules)
                self.assertIn("tests.assembly.test_handoff_integrity_scenarios", route.modules)
                if box == "conductor":
                    self.assertIn("tests.contracts.test_review_engine", route.modules)
                    self.assertIn("tests.assembly.test_wave_a_plan_tree_review2", route.modules)

    def test_box_local_with_missing_consumer_falls_back_to_release_full(self):
        missing = "tests/contracts/test_codex_runner.py"
        for directory, names in zip(router.TEST_DIRECTORIES, router.BOX_TESTS["worktree_occ"]):
            for name in names:
                path = f"{directory}/{name}.py"
                if path != missing:
                    self.write(path)
        base = self.commit("test consumers with a missing contract test")
        self.write("boxes/worktree_occ/_delivery.py", "updated implementation\n")
        route = router.route_changes(self.root, base)
        self.assertEqual(route.tier, "release-full")
        self.assertEqual(route.reason, f"configured test path missing {missing!r}")

    def test_core_paths_and_multi_box_changes(self):
        cases = (
            ("boxes/worktree_occ/engine.py", "boxes/fact_ledger/ledger.py"),
            ("boxes/unmapped/engine.py",),
            ("contracts/example.py",),
            ("vocab/example.py",),
            ("assembly/container.py",),
            ("scripts/checks/docs_history.py",),
            ("scripts/checks/check_model_policy.py",),
            ("scripts/checks/check_handoff_contracts.py",),
            ("scripts/checks/check_review_ssot.py",),
            ("scripts/checks/check_hardcoding_ssot.py",),
            ("scripts/checks/check_fast.py",),
            ("scripts/checks/baselines/example.baseline.json",),
            ("doc-budgets.json",),
            ("tests/contracts/test_new.py",),
            ("tests/contracts/test_port_conformance.py",),
            ("tests/contracts/test_codex_protocol_schema.py",),
            ("tests/assembly/test_handoff_integrity_scenarios.py",),
        )
        for paths in cases:
            with self.subTest(paths=paths):
                for path in paths:
                    self.write(path)
                route = router.route_changes(self.root, self.base)
                self.assertEqual(route.tier, "core-full")
                self.assertEqual(route.history, paths == ("scripts/checks/docs_history.py",))
                for path in paths:
                    (self.root / path).unlink()

    def test_release_inputs_override_core_routing(self):
        self.write("doc-budgets.json")
        for path in (
            "model-policy.json", "contracts/policies/model_policy.py",
            "guard-policy.json", "contracts/ports/guard_contract.py", "contracts/policies/guard_policy.py",
            "review-policy.json", "contracts/ports/review_contract.py", "contracts/policies/review_policy.py",
            "vocab/protocol.py", "contracts/primitives/runtime_env.py",
            "contracts/cli/receipt_contract.py",
            "assembly/build_release.py", "assembly/bbx_mcp.py", "assembly/runtime_hook.py",
            "assembly/bbx_cli.py", "boxes/conductor/plugin.json", "boxes/conductor/rules/WORKFLOWS.md",
            "boxes/security_guard/defaults.py", "scripts/publish-release.sh", "repo-layout.json",
            "tests/assembly/_assembly_test_base.py", "tests/assembly/fixtures.py",
            "tests/assembly/fake_codex_server.py", "tests/contracts/_occ_test_base.py",
            "tests/contracts/_codex_runner_test_base.py", "tests/assembly/test_assembly_release.py",
            "unmapped/content.txt",
        ):
            with self.subTest(path=path):
                self.write(path)
                route = router.route_changes(self.root, self.base)
                self.assertEqual(route.tier, "release-full")
                if path in ("guard-policy.json", "contracts/ports/guard_contract.py", "contracts/policies/guard_policy.py",
                            "review-policy.json", "contracts/ports/review_contract.py", "contracts/policies/review_policy.py"):
                    self.assertEqual(route.reason, f"release or shared test input {path!r}")
                (self.root / path).unlink()

    def test_main_uses_origin_base_and_skips_an_origin_pointing_to_head(self):
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.write("repo-layout.json")
        previous = self.commit("release input")
        self.write("docs/latest.md")
        head = self.commit("docs only")

        route = router.route_changes(self.root)
        self.assertEqual((route.tier, route.base_sha), ("release-full", self.base))

        self.git("update-ref", "refs/remotes/origin/main", head)
        route = router.route_changes(self.root)
        self.assertEqual((route.tier, route.base_sha, route.paths), ("docs-only", previous, ("docs/latest.md",)))

        self.git("branch", "-m", "feature")
        route = router.route_changes(self.root)
        self.assertEqual((route.tier, route.base_sha), ("release-full", previous))

    def test_merge_fallback_compares_first_parent(self):
        self.git("checkout", "-qb", "feature")
        self.write("repo-layout.json")
        self.commit("feature release input")
        self.git("checkout", "-q", "main")
        self.write("docs/main-only.md")
        parent = self.commit("main docs")
        self.git("merge", "--no-ff", "--no-gpg-sign", "-qm", "land feature", "feature")

        route = router.route_changes(self.root)
        self.assertEqual((route.tier, route.base_sha, route.paths), ("release-full", parent, ("repo-layout.json",)))

    def test_clean_explicit_base_can_equal_head(self):
        explicit = router.route_changes(self.root, self.base)
        self.assertEqual((explicit.tier, explicit.paths), ("docs-only", ()))

    def test_main_root_runs_history_and_full_suite(self):
        self.write("docs/pending.md")
        for upstream in (None, self.base):
            with self.subTest(upstream=upstream):
                if upstream is not None:
                    self.git("update-ref", "refs/remotes/origin/main", upstream)
                route = router.route_changes(self.root)

                self.assertEqual((route.tier, route.base_sha), ("release-full", self.base))
                self.assertEqual(route.paths, ("docs/pending.md",))
                self.assertTrue(route.history)

                with patch.object(router.subprocess, "run") as run:
                    run.return_value.returncode = 0
                    self.assertEqual(router.run_route(self.root, route), 0)
                self.assertEqual([call.args[0][2:] for call in run.call_args_list], [
                    ["scripts/checks/check_docs_and_notes.py", "--mode", "history", "--base-sha", self.base],
                    ["scripts/run_tests_parallel.py", "tests/contracts", "tests/assembly"],
                ])

    def test_shallow_main_tip_runs_history_and_full_suite(self):
        self.write("docs/latest.md")
        head = self.commit("docs update")
        with tempfile.TemporaryDirectory() as directory:
            clone = Path(directory)
            self.git("clone", "-q", "--depth=1", self.root.as_uri(), str(clone))
            route = router.route_changes(clone)

            self.assertEqual((route.tier, route.base_sha), ("release-full", head))
            self.assertTrue(route.history)
            self.assertIn("no usable comparison base on main for cross-commit history verification", route.reason)
            with patch.object(router.subprocess, "run") as run:
                run.return_value.returncode = 0
                self.assertEqual(router.run_route(clone, route), 0)
            self.assertEqual([call.args[0][2:] for call in run.call_args_list], [
                ["scripts/checks/check_docs_and_notes.py", "--mode", "history", "--base-sha", head],
                ["scripts/run_tests_parallel.py", "tests/contracts", "tests/assembly"],
            ])

    def test_corrupt_git_metadata_does_not_use_snapshot_fallback(self):
        self.write(".git/HEAD", "invalid HEAD\n")
        with self.assertRaisesRegex(ValueError, "history verification failed: no usable historical base"):
            router.route_changes(self.root)

    def test_missing_main_uses_history_for_committed_archive_edit(self):
        archive = ".agents/notes/archived/a.md"
        self.write(archive)
        base = self.commit("archive note")
        self.git("branch", "-m", "feature")
        self.git("update-ref", "refs/remotes/origin/main", base)
        self.write(archive, "Modified archive\n")
        self.commit("edit archived note")
        self.write("docs/latest.md")
        self.commit("add latest docs")

        route = router.route_changes(self.root)
        self.assertEqual((route.tier, route.base_sha), ("release-full", base))
        self.assertIn(archive, route.paths)
        self.assertTrue(route.history)

        self.git("update-ref", "-d", "refs/remotes/origin/main")
        with self.assertRaisesRegex(ValueError, "pass a valid --base-sha"):
            router.route_changes(self.root)

        route = router.route_changes(self.root, base)
        self.assertIn(archive, route.paths)
        self.assertTrue(route.history)
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(check_docs_and_notes.main([
                "--root", str(self.root), "--mode", "history", "--base-sha", route.base_sha,
            ]), 1)
        self.assertIn("existing archive entry was changed or removed", output.getvalue())

    def test_invalid_explicit_base_and_missing_history_fail_before_dispatch(self):
        self.git("branch", "-m", "feature")
        self.write("docs/pending.md")
        cases = (
            (["--base-sha", "missing-commit"], "invalid --base-sha 'missing-commit'"),
            ([], "pass a valid --base-sha"),
        )
        for args, diagnostic in cases:
            for flags in ([], ["--dry-run"]):
                with self.subTest(args=args, flags=flags):
                    errors = StringIO()
                    with (patch.object(router, "ROOT", self.root), patch.object(router, "run_route") as run,
                          redirect_stderr(errors), self.assertRaises(SystemExit) as exit_status):
                        router.main([*args, *flags])
                    self.assertNotEqual(exit_status.exception.code, 0)
                    self.assertIn(diagnostic, errors.getvalue())
                    run.assert_not_called()

    def test_dry_run_reports_reason_and_does_not_start_checks(self):
        output = StringIO()
        self.write("README.md", "Updated\n")
        with patch.object(router, "ROOT", self.root), patch.object(router, "run_route") as run:
            with redirect_stdout(output):
                self.assertEqual(router.main(["--base-sha", self.base, "--dry-run"]), 0)
        run.assert_not_called()
        result = json.loads(output.getvalue())
        self.assertEqual((result["tier"], result["paths"]), ("docs-only", ["README.md"]))
        self.assertTrue(result["reason"])


class RouteExecutionTests(unittest.TestCase):
    def test_malformed_diff_output_is_rejected(self):
        for output in (b"M\0missing_terminator", b"R100\0missing_destination\0", b"U\0conflict.py\0"):
            with self.subTest(output=output), self.assertRaises(ValueError):
                list(router._diff_paths(output))

    def test_git_oid_accepts_both_hex_cases_for_supported_hashes(self):
        for oid in (b"aF" * 20, b"Ab" * 32):
            with self.subTest(oid=oid):
                self.assertEqual(router._oid(oid + b"\n"), oid.decode().lower())

    def test_core_assembly_covers_existing_and_required_modules(self):
        self.assertEqual(router.CORE_EXCLUDE_MODULES, router.RELEASE_SMOKE_MODULES)
        modules = {
            f"tests.assembly.{path.stem}"
            for path in (router.ROOT / "tests/assembly").glob("test_*.py")
            if path.is_file()
        }
        configured = [f"tests.assembly.{name}" for name in router.CORE_ASSEMBLY]
        self.assertIn("tests.assembly.test_handoff_integrity_scenarios", modules)
        self.assertCountEqual(configured, modules.difference(
            router.CORE_EXCLUDE_MODULES, {"tests.assembly.test_observer_subproject"},
        ))

    def test_repository_routes_require_handoff_consumers(self):
        for box in router.BOX_TESTS:
            with self.subTest(box=box):
                required = ["tests/assembly/test_handoff_integrity_scenarios.py"]
                if box in ("worktree_occ", "review_engine", "codex_runner"):
                    required.append("tests/contracts/test_port_conformance.py")
                if box == "codex_runner":
                    required.append("tests/contracts/test_codex_protocol_schema.py")
                if box in ("fact_ledger", "security_guard", "codex_runner", "worktree_occ"):
                    required.append("tests/contracts/test_runtime_env.py")
                if box in ("security_guard", "codex_runner", "worktree_occ"):
                    required.append("tests/contracts/test_vocab_protocol.py")
                if box == "worktree_occ":
                    required.append("tests/contracts/test_receipt_contract.py")
                for path in required:
                    self.assertTrue((router.ROOT / path).is_file(), path)
                route = router._select_route(router.ROOT, "", (f"boxes/{box}/source.py",), set())
                self.assertEqual(route.tier, "box-local", route.reason)
                for path in required:
                    self.assertIn(router._test_module(path), route.modules)

    def test_snapshot_without_git_runs_all_tests_without_history(self):
        with tempfile.TemporaryDirectory() as snapshot:
            root = Path(snapshot)
            output = StringIO()
            with patch.object(router, "ROOT", root), redirect_stdout(output):
                self.assertEqual(router.main(["--dry-run"]), 0)
            result = json.loads(output.getvalue())
            self.assertEqual(result["tier"], "release-full")
            self.assertEqual(result["base_sha"], "")
            self.assertFalse(result["history"])
            self.assertIn("no Git metadata", result["reason"])

            route = router.route_changes(root)
            with patch.object(router.subprocess, "run") as run:
                run.return_value.returncode = 0
                self.assertEqual(router.run_route(root, route), 0)
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0][2:], [
                    "scripts/run_tests_parallel.py", "tests/contracts", "tests/assembly",
                ])

    def test_snapshot_with_explicit_base_requires_git(self):
        with tempfile.TemporaryDirectory() as snapshot:
            with self.assertRaisesRegex(ValueError, "invalid --base-sha"):
                router.route_changes(Path(snapshot), "a" * 40)

    def test_dispatches_each_tier_with_correct_runner_arguments(self):
        modules = ("tests.contracts.test_codex_runner",)
        release_exclusions = (
            "tests.assembly.test_assembly_release,tests.assembly.test_assembly_publish_from_git,"
            "tests.assembly.test_assembly_mcp_snapshot,tests.assembly.test_v10_assembly_smoke"
        )
        core_path = "contracts/example.py"
        core_args = [*router.TEST_DIRECTORIES, "--exclude-modules"]
        cases = (
            ("docs-only", (), (), None),
            ("box-local", (), modules, [*modules, "--max-workers", "4"]),
            ("core-full", (core_path,), (), [*core_args, release_exclusions]),
            ("release-full", (), (), list(router.TEST_DIRECTORIES)),
        )
        root = Path(".")
        for tier, paths, selected, runner_args in cases:
            with self.subTest(tier=tier, paths=paths), patch.object(router.subprocess, "run") as run:
                run.return_value.returncode = 0
                route = router.Route(tier, "a" * 40, paths, True, "test route", selected)
                self.assertEqual(router.run_route(root, route), 0)
                commands = [call.args[0][2:] for call in run.call_args_list]
                expected = [["scripts/checks/check_docs_and_notes.py", "--mode", "history", "--base-sha", "a" * 40]]
                if runner_args is not None:
                    expected.append(["scripts/run_tests_parallel.py", *runner_args])
                self.assertEqual(commands, expected)

    def test_failed_history_fence_prevents_tests(self):
        route = router.Route("release-full", "b" * 40, (), True, "test route")
        with patch.object(router.subprocess, "run") as run:
            run.return_value.returncode = 1
            self.assertEqual(router.run_route(Path("."), route), 1)
            run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
