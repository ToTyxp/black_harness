"""Check bound runtime implementations against the public ports."""

from contextlib import nullcontext
import fcntl
from inspect import Parameter, getmembers, iscoroutinefunction, isfunction, signature
from unittest.mock import create_autospec, patch

from boxes.review_engine import ReviewEngine
from boxes.worktree_occ import WorktreeOccEngine
from contracts.ports.guard_contract import SecurityGuardPort
from contracts.ports.lead_contract import LeadPort
from contracts.ports.ledger_contract import FactLedgerPort
from contracts.ports.review_contract import ReviewPort
from contracts.ports.runner_contract import CodexRunnerPort
from contracts.ports.worktree_contract import WorktreeOccPort
from tests._support.runtime import RuntimeTestBase
from vocab import BbxError


def _port(port):
    return create_autospec(port, instance=True, spec_set=True)


class RuntimePortTests(RuntimeTestBase):
    def test_bound_implementations_cover_every_port_method(self):
        rt = self.runtime
        self.assertIsInstance(rt.review, ReviewEngine)
        for port, box in (
            (WorktreeOccPort, rt.occ), (CodexRunnerPort, rt.runner), (ReviewPort, rt.review),
            (SecurityGuardPort, rt.guard), (FactLedgerPort, rt.ledger), (LeadPort, rt.relay),
        ):
            for name, declaration in getmembers(port, isfunction):
                if name.startswith("_"):
                    continue
                with self.subTest(port=port.__name__, method=name):
                    # An inherited Protocol stub has the right signature but no implementation.
                    self.assertIsNot(getattr(type(box), name), declaration)
                    method = getattr(box, name)
                    self.assertEqual(iscoroutinefunction(method), iscoroutinefunction(declaration))
                    # Compare bound parameters, including static exports and inherited lease methods.
                    expected = signature(declaration.__get__(box))
                    actual = signature(method)
                    detail = f"{type(box).__name__}.{name}{actual} must support {port.__name__}.{name}{expected}"
                    by_name = dict(actual.parameters)
                    for index, param in enumerate(expected.parameters.values()):
                        self.assertIn(param.name, by_name, detail)
                        found = by_name.pop(param.name)
                        if param.kind != Parameter.KEYWORD_ONLY:
                            self.assertEqual(list(actual.parameters)[index], param.name, detail)
                        self.assertEqual(found.replace(annotation=Parameter.empty),
                                         param.replace(annotation=Parameter.empty), detail)
                    for extra in by_name.values():
                        self.assertIsNot(extra.default, Parameter.empty, detail)

    def test_cutover_holds_launch_lock_through_drain_and_swap(self):
        lock = self.cfg_dir / ".pool-launch.lock"

        def check_locked():
            with lock.open("rb") as other, self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def drain(deadline):
            check_locked()
            calls.append(("drain", deadline))
            return drained

        def swap():
            check_locked()
            calls.append("swap")
            if error:
                raise RuntimeError("swap failed")

        runner = self.runtime.runner
        for drained, error in ((True, None), (False, "failed to drain"), (True, "swap failed")):
            with (self.subTest(error=error),
                  patch("boxes.codex_runner.runner.time.monotonic", return_value=100.0),
                  patch.object(runner, "_drain_until", side_effect=drain)):
                calls = []
                with self.assertRaisesRegex(RuntimeError, error) if error else nullcontext():
                    runner.drain_under_launch_lock(swap, 2.5)
                self.assertEqual(calls, [("drain", 102.5)] + (["swap"] if drained else []))
                with lock.open("rb") as other:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_occ_invalid_claim_do_not_dispatch(self):
        runner, guard = _port(CodexRunnerPort), _port(SecurityGuardPort)
        occ = WorktreeOccEngine(worker_turn=runner.run_turn, git_fence=guard.check_git_fence)
        with self.assertRaises(BbxError) as error:
            occ.run_job(self.tmp, lease_id="lease", generation=0)
        self.assertEqual(error.exception.code, "LEASE_MISMATCH")
        runner.run_turn.assert_not_called()
        guard.check_git_fence.assert_not_called()
