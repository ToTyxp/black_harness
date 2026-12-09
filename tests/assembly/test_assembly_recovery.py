"""Dirty delivery and recovery of interrupted stage publication."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from assembly.container import build_runtime
from boxes.worktree_occ import _git
from tests.assembly import _assembly_test_base


class AssemblyRecoveryTests(_assembly_test_base.RuntimeTestBase):
    def test_work_dirty_delivery_and_reverify_pending_stage(self) -> None:
        self.enterContext(patch.dict("os.environ", self._env()))
        rt = build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        repo = self.tmp / "recover"
        self.init_repo(repo)
        occ = rt.occ
        branch = "feat/dirty"
        child = Path(occ.child_create(repo, branch).child_wt)
        dirty = child / "untracked.txt"
        dirty.touch()
        args = (
            "work", str(repo), "--branch", branch, "--run-id", "dirty",
            "--intent", "SLICE_TARGET=ready.txt", "--verify-cmd", "test -s ready.txt",
        )
        failed = self._local_bbx(rt, *args, expected_code=1)
        self.assertEqual((failed["code"], failed["run_id"], failed["child_wt"]),
                         ("DIRTY_WORKTREE", "dirty", str(child)))
        self.assertTrue(failed["results"][0]["staged"])
        dirty.unlink()
        recovered = self._local_bbx(rt, *args)
        self.assertTrue(recovered["results"][0]["reused_staged"])

        occ.batch_init(
            repo, branch="feat/pending", goal="Pending publish", run_id="pending",
            slices=[{"slice_id": "one", "intent": "SLICE_TARGET=next.txt", "verify_cmd": "test -s next.txt",
                     "scope": {"allowed": ["next.txt"]}}],
        )
        attempt = self._local_bbx(rt, "run", str(repo), "pending", "one")
        staged_ref = _git.staged_ref("pending", "one")
        publish = _git.publish_ref

        def interrupt(repo_path, ref, oid):
            publish(repo_path, ref, oid)
            if ref == staged_ref:
                raise KeyboardInterrupt

        with patch.object(_git, "publish_ref", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            occ.reverify_slice(repo, "pending", "one", auto_stage=True, expect_round=1)
        resume = ("reverify", str(repo), "pending", "one", "--auto-stage", "--expect-round")
        stale = self._local_bbx(rt, *resume, "1", expected_code=1)
        self.assertEqual(stale["code"], "ROUND_CONFLICT")
        result = self._local_bbx(rt, *resume, "2")
        self.assertTrue(result["resumed_pending_stage"])
        self.assertEqual((result["staged_oid"], result["round_id"]), (attempt["head_sha"], "r2"))
