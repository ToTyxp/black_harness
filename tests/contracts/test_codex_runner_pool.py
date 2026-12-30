"""Isolation of running, queued and detaching turns in one pool."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from random import Random
from threading import Event
import time
import unittest
from unittest.mock import patch

from boxes.codex_runner import _stops, wire
from boxes.codex_runner.app_server import AppServer, TurnRoute
from boxes.codex_runner.daemon import Pool
from boxes.codex_runner.transport import control
from boxes.codex_runner.turn import Turn
from contracts.policies.model_policy import get_pool_policy
from contracts.ports.runner_contract import AttemptIdentity, BudgetEnvelope
from contracts.primitives.atomic_io import file_lock
from contracts.primitives.runtime_env import sandbox_prefix
from tests.contracts._codex_runner_test_base import ContractFakeCodex, LiveRunnerTestBase


class OfflinePoolTests(unittest.TestCase):
    def test_result_budget_counts_utf8_escapes_and_newline(self):
        result = dict(status=0, final='你"\\\n\x00' * 100, metrics={}, stop_unconfirmed=True)
        frame = {"frame_type": "result", **result}
        size = len(wire.encode(frame))
        with patch.object(wire, "MESSAGE_LIMIT", size):
            self.assertEqual(wire.result_frame(result), frame)
        with patch.object(wire, "MESSAGE_LIMIT", size - 1):
            failure = wire.decode(wire.encode(wire.result_frame(result)))
        self.assertEqual(failure["reason"], "result_too_large")
        self.assertTrue(failure["stop_unconfirmed"])
        self.assertEqual(failure["final"], "")

    def test_queued_inputs_cannot_share_one_new_terminal_or_reuse_known_turns(self):
        route = TurnRoute()
        route.dispatched("child", "parent", dict(id="spawn", tool="spawnAgent"))
        route.finished("child", "old")
        route.started("child", "running")
        for item_id in ("one", "two"):
            route.dispatched("child", "parent", dict(id=item_id, tool="sendInput"))
        for tid in ("new", "running", "old", "new"):
            route.finished("child", tid)
        self.assertIn("child", route.pending)
        route.finished("child", "another")
        self.assertFalse(route.pending)

    def test_early_child_terminal_counts_only_for_spawn(self):
        app = AppServer()
        route = app.routes["parent"] = TurnRoute()
        app.dispatch({"method": "turn/started", "params": {"threadId": "parent", "turn": {"id": "root"}}})
        child = dict(threadId="child", turn=dict(id="first", rootTurnId="root", status="completed"))
        app.dispatch({"method": "turn/completed", "params": child})
        for tool in ("spawnAgent", "sendInput"):
            item = dict(type="collabAgentToolCall", id=tool, tool=tool, receiverThreadIds=["child"])
            app.dispatch({"method": "item/completed", "params": dict(threadId="parent", item=item)})
        app.dispatch({"method": "turn/completed", "params": child})
        self.assertIn("child", route.pending)
        child["turn"] = dict(child["turn"], id="second")
        app.dispatch({"method": "turn/completed", "params": child})
        self.assertFalse(route.pending)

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


class SupervisorTests(LiveRunnerTestBase):
    subprocess_app_server = False

    def test_aggregate_result_limit_preserves_receipts_and_live_pool(self):
        start = ContractFakeCodex.start_turn
        chunk = 1024 * 1024
        text = Random(313).randbytes((wire.MESSAGE_LIMIT + 1024) // 2).hex()

        def stream(server, method, rid, params):
            start(server, method, rid, params)
            sid, tid = params["threadId"], self.log("turn/start")[-1]["turnId"]
            item = dict(id="answer", type="agentMessage", phase="final_answer")
            for offset in range(0, size, chunk):
                server.notice("item/agentMessage/delta", threadId=sid, turnId=tid, itemId=item["id"],
                              delta=text[offset:min(offset + chunk, size)])
            server.notice("item/completed", threadId=sid, turnId=tid, item=item)
            server.notice("turn/completed", threadId=sid, turn=dict(id=tid, status="completed"))

        pool = None
        with patch.object(ContractFakeCodex, "start_turn", stream):
            for generation, size in enumerate((wire.MESSAGE_LIMIT - 8192, wire.MESSAGE_LIMIT + 1024, 256), 1):
                with self.subTest(size=size):
                    bindings = []
                    request = replace(self.request, prompt="Idle turn", lease_id="aggregate", generation=generation,
                                      budget=BudgetEnvelope(attempt_id="one"), on_pool_binding=bindings.append)
                    result = self.runner.run_turn(request, request_id="request")
                    binding, = bindings
                    if pool is None:
                        pool = binding.pool_instance_id
                    self.assertEqual((result.pool_instance_id, result.session_id, result.turn_id),
                                     (pool, binding.thread_id, binding.turn_id))
                    self.assertEqual(result.started_attempt_ids, ("one",))
                    self.assertTrue(result.can_release_checkout)
                    proof = self.runner.recorded_stop("request", "one", "aggregate", generation, pool,
                                                      result.session_id, result.turn_id)
                    self.assertTrue(proof.confirmed, proof)
                    if size > wire.MESSAGE_LIMIT:
                        self.assertFalse(result.ok or result.can_retry_salvage)
                        self.assertEqual((result.exit_code, result.reason), (70, "result_too_large"))
                        self.assertIn(str(wire.MESSAGE_LIMIT), result.detail)
                        self.assertEqual(result.raw_text, "")
                        self.assertEqual(result.metrics["partial_output_bytes"], 0)
                    else:
                        self.assertTrue(result.ok, result.reason)
                        self.assertEqual(result.raw_text, text[:size])
                    live = self.runner.read_pool_live_status()
                    self.assertTrue(live.running and not live.stopping)
                    self.assertEqual(live.pool_instance_id, pool)

    def test_gc_requires_both_locks_free_and_preserves_stop_records(self):
        root = self.runner.turn_tmp_root
        self.runner.gc()
        self.assertFalse(root.exists() or self.config.exists())
        stale = root / (sandbox_prefix("turn", self.config) + "old")
        stale.mkdir(parents=True)
        unknown = root / "turn-old"
        unknown.mkdir()
        with patch.object(self.runner, "config_dir", self.path / "other"):
            result = self.runner.gc(apply=True)
        self.assertCountEqual(result["retained"], [str(stale.resolve()), str(unknown.resolve())])
        self.assertTrue(stale.exists())
        record = self.config / "turn-stops" / "receipt.json"
        record.parent.mkdir(parents=True)
        record.write_text("{}")
        for name in ("app-hold.lock", "pool.lock"):
            with file_lock(self.config / name):
                self.assertIsNone(self.runner.active_cow_paths())
                self.runner.gc(apply=True)
                self.assertTrue(stale.exists())
        self.assertEqual(self.runner.active_cow_paths(), ())
        self.assertEqual(self.runner.gc()["turn_tmp"], [str(stale.resolve())])
        self.assertTrue(stale.exists())
        self.runner.gc(apply=True)
        self.assertFalse(stale.exists())
        self.assertTrue(record.exists() and unknown.exists())

    def test_gc_snapshots_directories_before_query_and_rechecks_identity(self):
        root = self.runner.turn_tmp_root
        stale = root / (sandbox_prefix("turn", self.config) + "old")
        stale.mkdir(parents=True)
        link = root / "turn-link"
        link.symlink_to(self.repo)

        def replace_candidate():
            stale.rename(root / "turn-new")
            stale.mkdir()
            return ()

        with patch.object(self.runner, "_sandbox_liveness", side_effect=replace_candidate):
            self.runner.gc(apply=True)
        self.assertTrue(stale.exists() and (root / "turn-new").exists() and link.is_symlink())

    def _wait_phase(self, phase, *, queued=0):
        deadline = time.monotonic() + 3
        while True:
            status = control(self.transport, self.config, "status")
            if status["phase"] == phase and status["queued_read_turns"] == queued:
                return
            self.assertLess(time.monotonic(), deadline, status)
            time.sleep(0.02)

    def _check_replacement(self, executor, sibling, binding):
        self._wait_phase("DRAINING")
        waiting = executor.submit(self.runner.run_turn, self.request)
        self._wait_phase("DRAINING", queued=1)
        self.assertFalse(sibling.done() or waiting.done())
        self.assertTrue(self.runner.interrupt_turn(**binding).confirmed)
        self.assertFalse(sibling.result(2).pool_exited)
        replacement = waiting.result(3)
        self.assertTrue(replacement.ok, replacement)
        self.assertNotEqual(replacement.pool_instance_id, binding["pool_instance_id"])
        self.assertEqual(self.runner.read_pool_live_status().pool_instance_id, replacement.pool_instance_id)

    def test_failed_withdrawal_fences_replay_across_replacement(self):
        limits = replace(get_pool_policy(), max_active_turns=1, max_active_worker_turns=1)
        self.enterContext(patch("boxes.codex_runner.daemon.get_pool_policy", return_value=limits))
        healthy = replace(self.request, prompt="Idle turn", lease_id="healthy", generation=1, timeout_sec=6)
        queued = replace(self.request, lease_id="queued", generation=1, budget=BudgetEnvelope(attempt_id="one"))
        interrupt = dict(lease_id="queued", generation=1, request_id="request", attempt_id="one",
                         allow_unstarted_fence=True)
        with ThreadPoolExecutor(2) as executor:
            sibling = executor.submit(self.runner.run_turn, healthy)
            binding = self.wait_binding("healthy")
            pending = executor.submit(self.runner.run_turn, queued, request_id="request")
            self._wait_phase("OPEN", queued=1)
            with (patch("boxes.codex_runner._stops.write_private", side_effect=OSError("receipt unavailable")),
                  self.assertLogs(level="ERROR")):
                self.assertFalse(self.runner.interrupt_turn(**interrupt).confirmed)
            result = pending.result(2)
            self.assertTrue(result.start_unknown and result.stop_unconfirmed)
            self.assertIsNone(result.pool_instance_id)
            self.assertFalse(result.can_retry_salvage or result.started_attempt_ids)
            self.assertEqual(self.runner.run_turn(queued, request_id="request").reason, "lease_busy")
            self._check_replacement(executor, sibling, binding)
        proof = self.runner.recorded_stop("request", "one", "queued", 1, binding["pool_instance_id"], None, None)
        self.assertTrue(proof.proves_unstarted(AttemptIdentity("request", "one", "queued", 1)))
        self.assertEqual(proof.pool_instance_id, binding["pool_instance_id"])
        self.assertEqual(self.runner.run_turn(queued, request_id="request").reason, "lease_busy")
        self.assertEqual(len(self.log("turn/start")), 2)

    def test_immediate_prestart_receipt_failure_disables_salvage_and_blocks_replay(self):
        request = replace(self.request, lease_id="lease", generation=1, budget=BudgetEnvelope(attempt_id="one"))
        with (patch.object(Turn, "_start_and_run_turn", autospec=True, side_effect=TimeoutError) as start,
              patch.object(_stops, "write_private", side_effect=OSError("receipt unavailable")),
              self.assertLogs(level="ERROR")):
            result = self.runner.run_turn(request, request_id="request")
            self.assertTrue(result.start_unknown and result.stop_unconfirmed)
            self.assertIsNone(result.pool_instance_id)
            self.assertFalse(result.can_retry_salvage or result.started_attempt_ids)
            self._wait_phase("OPEN")
            self.assertEqual(self.runner.run_turn(request, request_id="request").reason, "lease_busy")
        identity = AttemptIdentity("request", "one", "lease", 1)
        proof = self.runner.interrupt_turn(pool_instance_id=result.pool_instance_id, lease_id="lease",
                                           generation=1, request_id="request", attempt_id="one")
        self.assertTrue(proof.proves_unstarted(identity))
        self.assertEqual(proof.pool_instance_id, start.call_args.args[0].pool_instance_id)
        self.assertEqual(self.runner.run_turn(request, request_id="request").reason, "lease_busy")
        self.assertFalse(self.log("turn/start"))

    def test_prestart_receipt_visible_after_write_error_keeps_issuing_pool(self):
        write = _stops.write_private

        def fail_after_replace(path, data):
            write(path, data)
            raise OSError("directory sync failed")

        request = replace(self.request, lease_id="lease", generation=1, budget=BudgetEnvelope(attempt_id="one"))
        with (patch.object(Turn, "_start_and_run_turn", side_effect=TimeoutError),
              patch.object(_stops, "write_private", fail_after_replace), self.assertLogs(level="ERROR")):
            result = self.runner.run_turn(request, request_id="request")
        self.assertTrue(result.start_unknown and result.stop_unconfirmed)
        self.assertFalse(result.can_retry_salvage or result.started_attempt_ids)
        proof = self.runner.recorded_stop("request", "one", "lease", 1, None, None, None)
        self.assertTrue(proof.proves_unstarted(AttemptIdentity("request", "one", "lease", 1)))
        self.assertEqual(result.pool_instance_id, proof.pool_instance_id)

    def test_late_receipt_failure_drains_without_killing_sibling(self):
        self.enterContext(patch("boxes.codex_runner._supervisor.DETACH_TIMEOUT_SEC", 0.05))
        healthy = replace(self.request, prompt="Idle turn", lease_id="healthy", generation=1, timeout_sec=6)
        late = replace(self.request, lease_id="late", generation=1, budget=BudgetEnvelope(attempt_id="late"))
        detach = Pool._detach_turn
        failed = Event()

        async def delay(pool, turn):
            if turn.attempt_id == "late":
                await asyncio.sleep(0.15)
            return await detach(pool, turn)

        def fail(*args):
            failed.set()
            raise OSError("receipt unavailable")

        with ThreadPoolExecutor(2) as executor:
            sibling = executor.submit(self.runner.run_turn, healthy)
            binding = self.wait_binding("healthy")
            with (patch.object(Pool, "_detach_turn", delay),
                  patch("boxes.codex_runner._supervisor.record_stop", fail), self.assertLogs(level="ERROR")):
                result = self.runner.run_turn(late, request_id="request")
                self.assertTrue(result.stop_unconfirmed)
                self.assertTrue(failed.wait(2))
            self.assertTrue(list((self.config / "turn-starts").glob("*.json")))
            proof = self.runner.interrupt_turn(pool_instance_id=result.pool_instance_id, lease_id="late",
                                               generation=1, request_id="request", attempt_id="late")
            self.assertTrue(proof.confirmed, proof)
            self.assertEqual((proof.thread_id, proof.turn_id), (result.session_id, result.turn_id))
            self._check_replacement(executor, sibling, binding)

    def test_send_input_needs_a_new_terminal_despite_old_child_history(self):
        self._check_send_input(list_only=False)

    def test_spawn_seen_only_in_list_cannot_confirm_queued_input(self):
        self._check_send_input(list_only=True)

    def test_list_rematches_spawn_after_send_input_completes_first(self):
        start = ContractFakeCodex.start_turn

        def dispatch(server, method, rid, params):
            start(server, method, rid, params)
            server.root = self.log("turn/start")[-1]["turnId"]
            for tool, event, tid in (("spawnAgent", "turn/started", "z-first"),
                                     ("sendInput", "turn/completed", "a-second")):
                item = dict(type="collabAgentToolCall", id=tool, tool=tool, receiverThreadIds=["child"])
                server.notice("item/completed", threadId=params["threadId"], item=item)
                status = "completed" if event == "turn/completed" else "inProgress"
                server.notice(event, threadId="child", turn=dict(id=tid, rootTurnId=server.root, status=status))

        def inspect(server, method, rid, params):
            rows = []
            if params["threadId"] == "child":
                rows = [dict(id=tid, rootTurnId=server.root, status="completed")
                        for tid in ("a-second", "z-first")]
            server.reply(rid, {"data": rows})

        with (patch.object(ContractFakeCodex, "start_turn", dispatch),
              patch.object(ContractFakeCodex, "turn_list", inspect)):
            result = self.runner.run_turn(replace(self.request, multi_agent=True))
        self.assertTrue(result.ok)
        self.assertFalse(result.stop_unconfirmed)
        self.assertEqual({row["threadId"] for row in self.log("thread/unsubscribe")},
                         {"child", result.session_id})
        self.assertEqual(self.runner.read_pool_live_status().active_turns, 0)

    def _check_send_input(self, *, list_only):
        start = ContractFakeCodex.start_turn
        release = Event()
        inspected = Event()

        def dispatch(server, method, rid, params):
            start(server, method, rid, params)
            server.root = self.log("turn/start")[-1]["turnId"]
            item = dict(type="collabAgentToolCall", id="send", tool="sendInput", receiverThreadIds=["child"])
            if list_only:
                spawn = dict(item, id="spawn", tool="spawnAgent")
                for event in ("item/started", "item/completed"):
                    server.notice(event, threadId=params["threadId"], item=spawn)
            else:
                server.notice("turn/completed", threadId="child",
                              turn=dict(id="old", status="completed", rootTurnId=server.root))
            for event in ("item/started", "item/completed"):
                server.notice(event, threadId=params["threadId"], item=item)

        def inspect(server, method, rid, params):
            rows = []
            if params["threadId"] == "child":
                inspected.set()
                rows.append(dict(id="new" if release.is_set() else "old", status="completed",
                                 rootTurnId=server.root))
            server.reply(rid, {"data": rows})

        self.enterContext(patch("boxes.codex_runner._supervisor.DETACH_TIMEOUT_SEC", 0.15))
        with (patch.object(ContractFakeCodex, "start_turn", dispatch),
              patch.object(ContractFakeCodex, "turn_list", inspect)):
            result = self.runner.run_turn(replace(self.request, multi_agent=True))
            self.assertTrue(inspected.is_set())
            self.assertTrue(result.stop_unconfirmed)
            self.assertFalse(self.log("thread/unsubscribe"))
            release.set()
            self.wait_idle()

    def test_stalled_turn_retains_session_and_reaps_only_after_sibling_finishes(self):
        self.enterContext(patch("boxes.codex_runner._supervisor.DETACH_TIMEOUT_SEC", 0.05))
        self.enterContext(patch("boxes.codex_runner._supervisor.STALLED_DETACH_TIMEOUT_SEC", 0.25))
        healthy = replace(self.request, prompt="Idle turn", lease_id="healthy", generation=1, timeout_sec=6)
        stuck = replace(self.request, prompt="Unconfirmed interrupt", lease_id="stuck", generation=1,
                        cwd=str(self.repo), sandbox="cow",
                        budget=BudgetEnvelope(attempt_id="one"), timeout_sec=0.1)
        with ThreadPoolExecutor(2) as executor:
            sibling = executor.submit(self.runner.run_turn, healthy)
            binding = self.wait_binding("healthy")
            result = self.runner.run_turn(stuck, request_id="request")
            self.assertTrue(result.stop_unconfirmed)
            self.assertFalse(result.pool_exited or result.can_retry_salvage)
            self.assertEqual(self.runner.read_pool_live_status().active_turns, 2)
            self.assertIn(str(self.repo.resolve()), self.runner.active_cow_paths())
            temporary, = self.runner.turn_tmp_root.glob("turn-*")
            self.runner.gc(apply=True)
            self.assertTrue(temporary.exists())
            resume = self.runner.run_turn(replace(self.request, session_id=result.session_id))
            self.assertEqual((resume.exit_code, resume.reason), (74, "session_busy"))
            self.assertTrue(self.runner.run_turn(self.request).ok)
            self._check_replacement(executor, sibling, binding)
        self.wait_idle()
        self.assertEqual(self.runner.active_cow_paths(), ())
        self.assertFalse(temporary.exists())
        self.assertTrue(self.runner.recorded_stop("request", "one", "stuck", 1, result.pool_instance_id,
                                                  result.session_id, result.turn_id).confirmed)

    def test_queued_turn_resolves_tiers_only_after_slot_grant(self):
        limits = replace(get_pool_policy(), max_active_worker_turns=1)
        self.enterContext(patch("boxes.codex_runner.daemon.get_pool_policy", return_value=limits))
        self.use_rejection_fixture()
        queued = Event()
        public_status = {}
        admit = Pool._admit_waiters
        created = []
        make = Pool._make_turn

        def observe(pool):
            admit(pool)
            if pool._waiting:
                public_status.update(pool.status(public=True))
                pool._record_unsupported_tier("fixed", "ultrafast")
                queued.set()

        def capture(pool, *args):
            created.append(make(pool, *args))
            return created[-1]

        self.enterContext(patch.object(Pool, "_admit_waiters", observe))
        self.enterContext(patch.object(Pool, "_make_turn", capture))
        worker = replace(self.request, role="worker", model="fixed", timeout_sec=5)
        first = replace(worker, prompt="Idle turn", lease_id="first", generation=1)
        waiting_cwd = self.path / "waiting"
        waiting_cwd.mkdir()
        with ThreadPoolExecutor(max_workers=2) as executor:
            active = executor.submit(self.runner.run_turn, first)
            binding = self.wait_binding("first")
            waiting = executor.submit(self.runner.run_turn, replace(worker, cwd=str(waiting_cwd)))
            self.assertTrue(queued.wait(2))
            self.assertNotIn("active_sandboxes", public_status)
            self.assertEqual(set(self.runner.active_cow_paths()), {str(self.cwd.resolve()), str(waiting_cwd.resolve())})
            self.assertFalse(self.runner.turn_tmp_root.exists())
            self.assertEqual((public_status["active_worker_turns"], public_status["queued_worker_turns"]), (1, 1))
            self.assertTrue(public_status["live_turns"][0]["is_worker"])
            self.assertGreaterEqual(public_status["oldest_worker_queue_ms"], 0)
            self.assertEqual(public_status["oldest_non_worker_queue_ms"], 0)
            self.assertEqual(len(created), 1)
            self.assertTrue(self.runner.interrupt_turn(**binding).confirmed)
            self.assertFalse(active.result(2).pool_exited)
            self.assertTrue(waiting.result(2).ok)
        self.assertEqual([entry["serviceTier"] for entry in self.log("turn/start")], ["ultrafast", "fast"])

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
