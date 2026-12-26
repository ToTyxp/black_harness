"""Cross-check the native prompt and common CLI/MCP confirmation route."""

from pathlib import Path
import subprocess
from unittest.mock import patch

from assembly._defaults import CONFIRM_TIMEOUT_SEC
from assembly.confirmation import Confirmation, confirm_merge
from vocab import BbxError
from contracts.cli.cli_contract import mcp_args_to_cli_argv
from contracts.ports.worktree_contract import MergeConfirmation
from tests.assembly._assembly_test_base import RuntimeTestBase
from tests.assembly.fixtures import git


class ConfirmationTests(RuntimeTestBase):
    def test_only_positive_dialog_result_counts(self):
        request = MergeConfirmation(Path('/project "a"'), "feat/a", "instance", 1, "a"*40, "b"*40, "2 files", True)
        with patch("assembly.confirmation.subprocess.run") as run:
            for code, text, ok in ((1, "approved", False), (0, "denied", False), (0, "", False), (0, "approved\n", True)):
                run.return_value = subprocess.CompletedProcess([], code, text)
                if ok:
                    self.assertTrue(confirm_merge(request))
                else:
                    with self.assertRaises(BbxError) as caught:
                        confirm_merge(request)
                    self.assertEqual(caught.exception.details["reason"], "denied" if text == "denied" else "unavailable")
            self.assertEqual(run.call_args.kwargs["timeout"], CONFIRM_TIMEOUT_SEC + 5)
            argv = run.call_args.args[0]
            self.assertIn(str(request.repo), argv[-2])
            self.assertNotIn("体量提示", argv[-2])
            self.assertNotIn(str(request.repo), argv[2])
            for error in (OSError(), subprocess.TimeoutExpired(argv, 1)):
                run.side_effect = error
                with self.assertRaises(BbxError) as caught:
                    confirm_merge(request)
                self.assertEqual(caught.exception.details["reason"],
                                 "timeout" if isinstance(error, subprocess.TimeoutExpired) else "unavailable")

    def test_mcp_coordinator_and_cli_share_merge_confirmation(self):
        repo = self.tmp / "checkout"
        base = self.init_repo(repo)
        branch = {"repo": str(repo), "branch": "feat/a"}
        argv, _ = mcp_args_to_cli_argv("branch", dict(branch, coordinator="codex", gate="true", goal="Add a file"))
        snapshot = self._local_bbx(self.runtime, *argv)
        self.assertEqual(snapshot["coordinator"], "codex")
        child = Path(snapshot["child_wt"])
        (child / "assembly").mkdir()
        (child / "assembly/large.py").write_text("# line\n" * 501)
        (child / "assembly/complex.py").write_text("def check(x):\n" + "    if x: return\n" * 30)
        expected = ["assembly/complex.py (31 lines [new], max CC=31 in check)", "assembly/large.py (501 lines [new])"]
        git(child, "add", "assembly")
        git(child, "commit", "-m", "Add a file")
        with self.runtime.occ.open_branch_review(repo, "feat/a") as review:
            report = {"verdict": "PASS", "intent_aligned": True}
            self.runtime.occ.commit_branch_review(repo, review, report, frozen_objective_reviewed=True,
                                                  review_mode="trunk_final")
        argv, _ = mcp_args_to_cli_argv("merge-main", dict(branch, verified_sha=review.head_sha))
        with patch("assembly.confirmation.confirm_operation", side_effect=[Confirmation.DENIED, Confirmation.APPROVED]) as ask:
            failed = self._local_bbx(self.runtime, *argv, expected_code=1)
            self.assertEqual(failed["code"], "MERGE_CONFIRMATION_REQUIRED")
            self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), base)
            receipt = self._local_bbx(self.runtime, "merge-main", str(repo), "feat/a", review.head_sha)
            self.assertTrue(receipt["ok"])
            self.assertEqual(receipt["hotspot_advisories"], expected)
            for call in ask.call_args_list:
                self.assertTrue(call.args[0].endswith("\n\n体量提示（非阻断）：\n• " + "\n• ".join(expected)))
            self.assertEqual(ask.call_count, 2)
            self.assertIn(review.head_sha, ask.call_args.args[0])
            self.assertEqual(git(repo, "rev-parse", "HEAD").stdout.strip(), review.head_sha)
