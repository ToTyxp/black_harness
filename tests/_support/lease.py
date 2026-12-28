"""Lease registration and settlement fixtures for OCC and detached job hosts."""

import json
import subprocess
import sys

from boxes.worktree_occ import WorktreeOccEngine
from contracts.ports.worktree_contract import BranchContract
from tests.contracts._occ_test_base import DEFAULT_VERIFY_CMD, OccTestBase
from vocab import BbxError


def spec(sid, pattern=None, pins=()):
    return {"slice_id": sid, "scope": {"allowed": [pattern or f"src/{sid}.txt"]},
            "intent": "Write one file", "read_pins": pins, "verify_cmd": DEFAULT_VERIFY_CMD}


def crash_before_connect(runtime_dir, repo, branch, config, logs, *, legacy=False, context_path=""):
    """Leave a charged worker behind using only the selected runtime's own code."""
    script = """
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

from assembly.container import build_runtime

repo, branch, config, logs, legacy, context_path = sys.argv[1:]
runtime = build_runtime(config_dir=Path(config), log_dir=Path(logs))
if legacy == "True":
    from boxes.worktree_occ import _jj_backend
    patch.object(_jj_backend, "require_version").start()
    patch.object(_jj_backend, "_create_workspace", return_value={}).start()
    patch.object(_jj_backend, "inspect_worker_binding", return_value=(Path(repo), Path(repo).parent)).start()
ticket, = runtime.occ.submit(
    repo, branch=branch, request_id="preconnect",
    slices=[dict(slice_id="worker", scope={"allowed": ["preconnect"]}, intent="Edit", verify_cmd="true")],
).tickets
print(json.dumps(asdict(ticket)), flush=True)

if context_path:
    from boxes.codex_runner._stops import record_stop
    from contracts.ports.runner_contract import PoolBinding, TurnResult
    from contracts.primitives.batch_edits import ContextRead

def dispatch(request, *, request_id):
    if not context_path or request.session_id:
        os._exit(17)
    binding = PoolBinding("parent-pool", "thread", "parent", request.lease_id, request.generation)
    request.on_pool_binding(binding)
    request.confirm_start(request.budget.attempt_id)
    record_stop(Path(config), request_id, request.budget.attempt_id, binding)
    return TurnResult(True, 0, worker_state="need_context", reads=(ContextRead(context_path, 1, 1),),
                      session_id=binding.thread_id)

runtime.runner.run_turn = dispatch
runtime.occ.run_job(repo, lease_id=ticket.lease_id, generation=ticket.generation)
"""
    child = subprocess.run(
        [sys.executable, "-B", "-c", script, repo, branch, config, logs, str(legacy), context_path],
        cwd=runtime_dir, capture_output=True, text=True, timeout=20,
    )
    if child.returncode != 17:
        raise AssertionError((child.returncode, child.stdout, child.stderr))
    return json.loads(child.stdout)


class LeaseKernelBase(OccTestBase):
    def setUp(self):
        super().setUp()
        self.engine = WorktreeOccEngine(self.edit_worker)
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Delivery"))
        self.child = self.engine.resolve_child_worktree(self.repo, "delivery").child_wt

    def job(self, key, generation=1):
        return self.engine.run_job(self.repo, lease_id=key, generation=generation)

    def submit(self, key, *slices):
        return self.engine.submit(self.repo, branch="delivery", request_id=key, slices=slices)

    def wait(self, *keys):
        return self.engine.wait_any(self.repo, branch="delivery", lease_ids=keys, timeout_sec=0)

    def abort(self, key, callback=None):
        return self.engine.abort_lease(self.repo, branch="delivery", lease_id=key, confirm_stopped=callback)

    def check_error(self, code, fn, *args, **kwargs):
        with self.assertRaises(BbxError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
