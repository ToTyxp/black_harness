"""Dirty delivery and recovery of interrupted stage publication."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from assembly.container import build_runtime
from boxes.worktree_occ import _git
from tests.assembly import _assembly_test_base


class AssemblyRecoveryTests(_assembly_test_base.AssemblyTestBase):
    def test_work_dirty_delivery_and_reverify_pending_stage(self) -> None:
        repo = self.tmp / "recover"
        self.init_repo(repo)
        occ = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir).occ
        branch = "feat/dirty"
        child = Path(occ.child_create(repo, branch).child_wt)
        dirty = child / "untracked.txt"
        dirty.touch()
        args = (
            "work", str(repo), "--branch", branch, "--run-id", "dirty",
            "--intent", "SLICE_TARGET=ready.txt", "--verify-cmd", "test -s ready.txt",
        )
        code, failed = self._run_bbx(*args)
        self.assertEqual((code, failed["code"], failed["run_id"], failed["child_wt"]),
                         (1, "DIRTY_WORKTREE", "dirty", str(child)))
        self.assertTrue(failed["results"][0]["staged"])
        dirty.unlink()
        code, recovered = self._run_bbx(*args)
        self.assertEqual(code, 0, recovered)
        self.assertTrue(recovered["results"][0]["reused_staged"])

        occ.batch_init(
            repo, branch="feat/pending", goal="Pending publish", run_id="pending",
            slices=[{"slice_id": "one", "intent": "SLICE_TARGET=next.txt", "verify_cmd": "test -s next.txt",
                     "scope": {"allowed": ["next.txt"]}}],
        )
        code, attempt = self._run_bbx("run", str(repo), "pending", "one")
        self.assertEqual(code, 0, attempt)
        staged_ref = _git.staged_ref("pending", "one")
        publish = _git.publish_ref

        def interrupt(repo_path, ref, oid):
            publish(repo_path, ref, oid)
            if ref == staged_ref:
                raise KeyboardInterrupt

        with patch.object(_git, "publish_ref", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            occ.reverify_slice(repo, "pending", "one", auto_stage=True, expect_round=1)
        resume = ("reverify", str(repo), "pending", "one", "--auto-stage", "--expect-round")
        code, stale = self._run_bbx(*resume, "1")
        self.assertEqual((code, stale["code"]), (1, "ROUND_CONFLICT"))
        code, result = self._run_bbx(*resume, "2")
        self.assertEqual(code, 0, result)
        self.assertTrue(result["resumed_pending_stage"])
        self.assertEqual((result["staged_oid"], result["round_id"]), (attempt["head_sha"], "r2"))
