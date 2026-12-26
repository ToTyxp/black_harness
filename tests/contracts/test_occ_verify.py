"""Managed checkout retention and local gate cleanup."""

from io import BytesIO
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _verify
from contracts.primitives import atomic_io
from tests.contracts._occ_test_base import DEFAULT_VERIFY_CMD, OccTestBase, command, commit_paths


class CowExam(OccTestBase):
    def test_unconfirmed_checkout_survives_exit_and_inner_gate_cleans_up(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        with engine.create_cow_sandbox(self.repo) as handle:
            root = handle.checkout.parent.parent
            self.assertTrue(engine.verify_checkout(handle.checkout, DEFAULT_VERIFY_CMD).ok)
            self.assertEqual(list(root.iterdir()), [handle.checkout.parent])
        self.assertTrue(handle.checkout.is_dir())
        handle.mark_stopped()
        self.assertFalse(handle.checkout.parent.exists())

    def test_candidate_only_git_view_and_route_attribution(self):
        paths = ("app/[[...slug]]/page.tsx", "src/app/[locale]/page.tsx")
        for name in paths:
            path = self.repo / name
            path.parent.mkdir(parents=True)
            path.write_text("route")
        commit_paths(self.repo, "routes", ".")
        head = command(self.repo, "rev-parse", "HEAD").stdout.strip()
        gate = (f'test "$(git rev-parse HEAD)" = {head} && ! git symbolic-ref -q HEAD '
                f'&& ! git cat-file -e {self.base} && test ! -e .git/objects/info/alternates '
                '&& test -z "$(git remote)" && git diff --exit-code HEAD && git ls-files '
                '&& test -d "$GOMODCACHE" && test "$CARGO_TARGET_DIR" = "$TMPDIR/cache/cargo-target"')
        result = _verify.verify(self.repo, head, gate)
        self.assertTrue(result.ok, result)
        self.assertTrue(set(paths).issubset(result.matched_repo_paths))
        self.assertEqual(command(self.repo, "symbolic-ref", "HEAD").stdout.strip(), "refs/heads/main")

    def test_changed_gate_evidence_has_one_preview(self):
        for change in ("echo change >base.txt", "git rm --cached base.txt",
                       "git symbolic-ref HEAD refs/heads/new", "git update-index --skip-worktree base.txt"):
            with self.subTest(change=change):
                result = _verify.verify(self.repo, self.base, f'printf "%50000s" x && {change}')
                self.assertEqual(result.reason, "VERIFY_CHECKOUT_CHANGED")
                self.assertEqual(result.output_tail.count("[... elided"), 1)
                self.assertEqual((self.repo / "base.txt").read_text(), "base\n")

    def test_cleanup_error_preserves_gate_verdict(self):
        remove = atomic_io.rmtree_owned

        def cleanup(root):
            remove(root)
            raise PermissionError("cleanup failure")

        with patch.object(atomic_io, "rmtree_owned", cleanup), self.assertLogs(level="WARNING"):
            result = _verify.verify_checkout(self.repo, DEFAULT_VERIFY_CMD)
        self.assertTrue(result.ok, result)

    def test_path_and_evidence_survive_log_read_boundaries(self):
        log = BytesIO(b" " * (65536 - 3) + b"base.txt\n" + b" " * (65536 - 5) + b"[no test files]\n")
        self.assertEqual(_verify._log_facts(log, self.repo), (True, ("base.txt",), 2))

    def test_explicit_zero_without_any_positive_evidence(self):
        for output, vacuous in (("? pkg [no test files]", True), ("cargo check", False),
                                ("? pkg [no test files]\nok pkg/sub 0.3s", False),
                                ("Ran 0 tests\nRan 1 test in 0.5s", False),
                                ("no tests ran\n3 passed", False)):
            with self.subTest(output=output):
                result = _verify.verify(self.repo, self.base, f"printf '%s\\n' '{output}'")
                self.assertEqual(result.vacuous, vacuous, result)
                self.assertEqual(result.ok, not vacuous, result)
