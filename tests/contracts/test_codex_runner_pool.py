"""Isolation of running, queued and detaching turns in one pool."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import time
from unittest.mock import patch

from boxes.codex_runner.app_server import AppServer, TurnRoute
from boxes.codex_runner.daemon import Pool
from contracts.policies.model_policy import get_pool_policy
from contracts.ports.runner_contract import BudgetEnvelope
from tests.contracts._codex_runner_test_base import ContractFakeCodex, LiveRunnerTestBase


class SupervisorTests(LiveRunnerTestBase):
    subprocess_app_server = False

    def test_stalled_turn_retains_session_and_reaps_only_after_sibling_finishes(self):
        self.enterContext(patch("boxes.codex_runner._supervisor.DETACH_TIMEOUT_SEC", 0.05))
        self.enterContext(patch("boxes.codex_runner._supervisor.STALLED_DETACH_TIMEOUT_SEC", 0.25))
        healthy = replace(self.request, prompt="Idle turn", lease_id="healthy", generation=1, timeout_sec=6)
        stuck = replace(self.request, prompt="Unconfirmed interrupt", lease_id="stuck", generation=1,
                        budget=BudgetEnvelope(attempt_id="one"), timeout_sec=0.1)
        with ThreadPoolExecutor(max_workers=1) as executor:
            sibling = executor.submit(self.runner.run_turn, healthy)
            binding = self.wait_binding("healthy")
            result = self.runner.run_turn(stuck, request_id="request")
            self.assertTrue(result.stop_unconfirmed)
            self.assertFalse(result.pool_exited or result.can_retry_salvage)
            self.assertEqual(self.runner.read_pool_live_status().active_turns, 2)
            resume = self.runner.run_turn(replace(self.request, session_id=result.session_id))
            self.assertEqual((resume.exit_code, resume.reason), (74, "session_busy"))
            self.assertTrue(self.runner.run_turn(self.request).ok)
            time.sleep(0.65)
            self.assertEqual(self.runner.run_turn(self.request).reason, "pool_draining")
            self.assertFalse(sibling.done())
            self.assertTrue(self.runner.interrupt_turn(**binding).confirmed)
            self.assertFalse(sibling.result(2).pool_exited)
        self.wait_idle()
        self.assertTrue(self.runner.recorded_stop("request", "one", "stuck", 1, result.pool_instance_id,
                                                  result.session_id, result.turn_id).confirmed)
        replacement = self.runner.run_turn(self.request)
        self.assertTrue(replacement.ok, replacement)
        self.assertNotEqual(replacement.pool_instance_id, result.pool_instance_id)

    def test_queued_turn_resolves_tiers_only_after_slot_grant(self):
        limits = replace(get_pool_policy(), max_active_write_turns=1)
        self.enterContext(patch("boxes.codex_runner.daemon.get_pool_policy", return_value=limits))
        self.use_rejection_fixture()
        queued = Event()
        admit = Pool._admit_waiters
        created = []
        make = Pool._make_turn

        def observe(pool):
            admit(pool)
            if pool._waiting:
                pool._record_unsupported_tier("fixed", "ultrafast")
                queued.set()

        def capture(pool, *args):
            created.append(make(pool, *args))
            return created[-1]

        self.enterContext(patch.object(Pool, "_admit_waiters", observe))
        self.enterContext(patch.object(Pool, "_make_turn", capture))
        write = replace(self.request, sandbox="worktree", role="worker", model="fixed", timeout_sec=5)
        first = replace(write, prompt="Idle turn", lease_id="first", generation=1)
        with ThreadPoolExecutor(max_workers=2) as executor:
            active = executor.submit(self.runner.run_turn, first)
            binding = self.wait_binding("first")
            waiting = executor.submit(self.runner.run_turn, write)
            self.assertTrue(queued.wait(2))
            self.assertEqual(len(created), 1)
            self.assertTrue(self.runner.interrupt_turn(**binding).confirmed)
            self.assertFalse(active.result(2).pool_exited)
            self.assertTrue(waiting.result(2).ok)
        self.assertEqual([entry["serviceTier"] for entry in self.log("turn/start")], ["ultrafast", "fast"])

    def test_root_turn_routes_child_before_collaboration_item_and_filters_nonterminal(self):
        app = AppServer()
        route = app.routes["parent"] = TurnRoute()
        app.dispatch({"method": "turn/started", "params": {"threadId": "parent", "turn": {"id": "root"}}})
        child = {"threadId": "child", "turn": {"id": "nested", "rootTurnId": "root", "status": "inProgress"}}
        app.dispatch({"method": "turn/started", "params": child})
        app.dispatch({"method": "turn/completed", "params": child})
        self.assertEqual(route.children, {"child"})
        self.assertIn(("child", "nested"), route.active)
        self.assertFalse(route.completed)

    def test_pending_child_is_discovered_and_confirmed_by_exact_list_entry(self):
        attempts = []
        interrupted = []
        start = ContractFakeCodex.start_turn

        def spawn(server, method, rid, params):
            start(server, method, rid, params)
            server.notice("item/completed", threadId=params["threadId"],
                          item={"type": "collabAgentToolCall", "receiverThreadIds": ["child"]})

        def inspect(server, method, rid, params):
            rows = []
            if params["threadId"] == "child":
                attempts.append(params)
                if len(attempts) > 1:
                    rows.append({"id": "nested", "status": "interrupted" if interrupted else "inProgress"})
            server.reply(rid, {"data": rows})

        def interrupt(server, method, rid, params):
            interrupted.append(params)
            server.reply(rid)

        with (patch.object(ContractFakeCodex, "start_turn", spawn),
              patch.object(ContractFakeCodex, "turn_list", inspect),
              patch.object(ContractFakeCodex, "interrupt", interrupt)):
            result = self.runner.run_turn(replace(self.request, multi_agent=True))
        self.assertTrue(result.ok, result)
        self.assertFalse(result.stop_unconfirmed)
        self.assertEqual(interrupted, [{"threadId": "child", "turnId": "nested"}])
        self.assertGreaterEqual(len(attempts), 3)
        self.assertEqual(attempts[0], {"threadId": "child", "sortDirection": "desc", "itemsView": "notLoaded"})
        for method in ("thread/backgroundTerminals/clean", "thread/unsubscribe"):
            self.assertEqual({row["threadId"] for row in self.log(method)}, {"child", result.session_id})
