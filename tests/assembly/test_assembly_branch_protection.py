"""Protection updates and landing of existing branch batches."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

from tests.assembly import _assembly_test_base
from tests.assembly.fixtures import git
from tests.contracts._occ_test_base import complete


class AssemblyBranchProtectionTests(_assembly_test_base.RuntimeTestBase):
    def test_nested_submit_replays_with_static_read_pins(self) -> None:
        repo = self.tmp / "nested"
        self.init_repo(repo, {"api.txt": "stable"})
        rt = self.runtime
        branch = "feat/nested"
        self._local_bbx(rt, "branch", str(repo), "--branch", branch, "--goal", "Deliver", "--gate", "true")
        spec = {"intent": "Create output", "verify_cmd": "true", "scope": {"allowed": ["out.txt"]},
                "edits": [{"op": "create", "path": "out.txt", "new": "done"}]}
        slices = [{"slice_id": "one", "read_pins": ["api.txt"], "spec": spec}]
        args = ("submit", str(repo), "--branch", branch, "--request-id", "nested", "--slices", json.dumps(slices))
        with patch("assembly.bbx_cli.launch_jobs"):
            first = self._local_bbx(rt, *args)
            replay = self._local_bbx(rt, *args)
        self.assertFalse(first["replayed"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["tickets"], first["tickets"])
        run = rt.occ.status(repo, replay["run_id"])["run"]
        self.assertEqual(run["slices"]["one"]["lease"]["read_pins"], [
            {"path": "api.txt", "blob_oid": git(repo, "rev-parse", "HEAD:api.txt").stdout.strip()},
        ])

    def test_workspace_inherits_repository_hash_even_when_default_changes(self) -> None:
        for algorithm, default in (("sha1", "sha256"), ("sha256", "sha1")):
            with self.subTest(algorithm=algorithm):
                repo = self.tmp / algorithm
                with patch.dict(os.environ, GIT_DEFAULT_HASH=algorithm):
                    base = self.init_repo(repo, {"format.txt": algorithm})
                with patch.dict(os.environ, GIT_DEFAULT_HASH=default):
                    run = self.runtime.occ.batch_init(repo, branch="feat/hash", slices=[
                        {"slice_id": "one", "intent": "Update format", "verify_cmd": "true",
                         "scope": {"allowed": ["format.txt"]},
                         "edits": [{"op": "edit", "path": "format.txt", "old": algorithm, "new": "updated"}]},
                    ])["run"]
                    result = self.runtime.occ.run_slice(repo, run["run_id"], "one")
                self.assertTrue(result["ok"], result)
                self.assertEqual(git(repo, "rev-parse", result["pinned_oid"] + "^").stdout.strip(), base)
                self.assertFalse(Path(run["slices"]["one"]["wt_real"]).exists())
                child = Path(run["child_wt"])
                self.assertEqual(git(child, "rev-parse", "--show-object-format").stdout.strip(), algorithm)
                self.assertEqual(git(child, "rev-parse", "HEAD").stdout.strip(), base)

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

        def worker(request, *, request_id=None):
            payload = json.loads(request.prompt)
            filename, = payload["scope"]["allowed"]
            return complete(request, filename, contents={filename: "delivered\n"})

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
