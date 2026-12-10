"""Protection updates and landing of existing branch batches."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from contracts.runner_contract import TurnResult
from tests.assembly import _assembly_test_base
from tests.assembly.fake_codex_server import commit_file


class AssemblyBranchProtectionTests(_assembly_test_base.RuntimeTestBase):
    def test_old_batches_land_by_actual_changes_after_protection_upsert(self) -> None:
        repo = self.tmp / "upsert"
        self.init_repo(repo, {"README.md": "locked\n", "held.txt": "held\n", "frozen.txt": "reserved\n"})
        rt = self.runtime
        branch = "feat/upsert"
        branch_args = ("branch", str(repo), "--branch", branch, "--goal", "Deliver", "--gate", "true")
        self._local_bbx(rt, *branch_args, "--protect", "held.txt")

        def batch(run_id, *paths):
            return rt.occ.batch_init(repo, branch=branch, run_id=run_id, slices=[
                {"slice_id": sid, "verify_cmd": "true", "scope": {"allowed": [name], "protected": ["README.md"]}}
                for sid, name in paths
            ])

        def worker(request):
            payload = json.loads(request.prompt)
            filename, = payload["scope"]["allowed"]
            cwd = Path(request.cwd)
            (cwd / filename).write_text("delivered\n", encoding="utf-8")
            commit_file(cwd, filename, payload["slice_id"])
            return TurnResult(True, 0, worker_state="completed")

        batch("safe", ("one", "safe.txt"))
        batch("blocked", ("one", "frozen.txt"))
        batch("repair", ("one", "repair.txt"), ("two", "other.txt"))
        with patch.object(rt.runner, "run_turn", side_effect=worker):
            for run_id in ("safe", "blocked"):
                self.assertTrue(rt.occ.run_slice(repo, run_id, "one", auto_stage=True)["staged"])
        updated = self._local_bbx(rt, *branch_args, "--protect", "held.txt,frozen.txt")
        child = Path(updated["child_wt"])
        login = f"[SUBAGENT_LOCK role=squad_lead branch={branch} repo={repo} protect=README.md]"

        def decision(tool, **args):
            return self._pre_tool_decision(rt, {
                "cwd": str(child), "lastUserInput": login,
                "toolCall": {"name": tool, "args": {"repo": str(repo), **args}},
            })["decision"]

        for run_id in ("safe", "blocked"):
            self.assertEqual(decision("bbx_status", run_id=run_id), "allow")
            self.assertEqual(decision("bbx_land_batch", run_id=run_id), "allow")
        self.assertEqual(decision("bbx_status", run_id="unknown"), "deny")
        self.assertTrue(self._local_bbx(rt, "land-batch", str(repo), "safe")["advanced"])
        blocked = self._local_bbx(rt, "land-batch", str(repo), "blocked", expected_code=1)
        self.assertEqual(blocked["code"], "GIT_FENCE_DENY")
        self.assertEqual((child / "frozen.txt").read_text(encoding="utf-8"), "reserved\n")

        update = {"run_id": "repair", "slice_id": "one"}
        self.assertEqual(decision("bbx_update_spec", **update, patch={"verify_cmd": "true"}), "deny")
        patch_scope = {"scope": {"allowed": ["repair.txt"], "protected": ["README.md", "frozen.txt"]}}
        self.assertEqual(decision("bbx_update_spec", **update, patch=patch_scope), "allow")
        self._local_bbx(rt, "update-spec", str(repo), "repair", "one", "--patch", json.dumps(patch_scope))
        self.assertEqual(decision("bbx_update_spec", **update, patch={"verify_cmd": "true"}), "allow")
        self.assertEqual(decision("bbx_update_spec", run_id="repair", slice_id="two",
                                  patch={"verify_cmd": "true"}), "deny")
