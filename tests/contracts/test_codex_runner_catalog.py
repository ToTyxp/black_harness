"""Model catalog refresh and service tier fallback contracts."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

from boxes.codex_runner.app_server import RpcRejected
from boxes.codex_runner.daemon import Pool, TurnConnection, parse_model_catalog
from boxes.codex_runner.home import inherited_effort, inherited_model, prepare_home
from boxes.codex_runner.turn import (
    normalize_service_tier, resolve_service_tier_candidates, should_fallback_service_tier,
    was_service_tier_silently_dropped,
)
from contracts.policies.model_policy import DEFAULT_SERVICE_TIER_PREFERENCE, VALID_SERVICE_TIERS, MODEL_CATALOG_TIMEOUT_SEC
from contracts.ports.runner_contract import AttemptIdentity, BudgetEnvelope
from tests.contracts._codex_runner_test_base import LiveRunnerTestBase


class CatalogCancellationTests(LiveRunnerTestBase):
    subprocess_app_server = False

    def setUp(self):
        super().setUp()
        self.refreshing = Event()
        self.release = asyncio.Event()
        self.listening = [Event(), Event()]
        self.connections = []
        self.calls = []
        refresh = Pool._refresh_model_catalog
        receive = TurnConnection.receive

        async def observe(connection):
            self.connections.append(connection)
            self.listening[len(self.connections) - 1].set()
            return await receive(connection)

        async def degraded(pool, *, effective_model=None):
            if pool._catalog_loaded:
                return await refresh(pool, effective_model=effective_model)
            self.pool = pool
            pool._catalog_loaded = True
            pool._catalog_loaded_at = time.monotonic() - pool.catalog_refresh_ttl_sec
            call = pool.app.call

            async def delayed(method, params, timeout=None):
                self.calls.append(method)
                if method == "model/list":
                    self.refreshing.set()
                    await self.release.wait()
                    return _catalog_response("fast")
                return await call(method, params, timeout=timeout)

            pool.app.call = delayed

        self.enterContext(patch.object(Pool, "_refresh_model_catalog", degraded))
        self.enterContext(patch.object(TurnConnection, "receive", observe))
        self.executor = self.enterContext(ThreadPoolExecutor(max_workers=2))
        self.addCleanup(self.socket_loop.loop.call_soon_threadsafe, self.release.set)
        self.cancel = Event()
        self.identity = AttemptIdentity("request", "one", "job", 1)
        request = replace(self.request, lease_id="job", generation=1, cancel_check=self.cancel.is_set,
                          budget=BudgetEnvelope(attempt_id="one"))
        self.first = self.executor.submit(self.runner.run_turn, request, request_id="request")
        self.assertTrue(self.refreshing.wait(2))
        self.assertTrue(self.listening[0].wait(2))

    def assert_withdrawn(self, status=130, reason="turn_cancelled"):
        result = self.first.result(2)
        self.assertEqual((result.exit_code, result.reason), (status, reason), result)
        self.assertFalse(result.start_unknown)
        self.assertEqual(result.started_attempt_ids, ())
        stop = self.runner.recorded_stop("request", "one", "job", 1, self.pool.pool_instance_id, None, None)
        self.assertTrue(stop.proves_unstarted(self.identity), stop)
        self.assertEqual(self.calls, ["model/list"])
        self.assertFalse(self.pool._waiting or self.pool._slots)

    def test_client_cancel_leaves_shared_refresh_running(self):
        second = self.executor.submit(self.runner.run_turn, self.request)
        self.assertTrue(self.listening[1].wait(2))
        self.cancel.set()
        self.assert_withdrawn()
        self.assertFalse(self.pool._catalog_refresh_task.done())
        self.socket_loop.loop.call_soon_threadsafe(self.release.set)
        self.assertTrue(second.result(2).ok)
        self.assertEqual(self.calls.count("model/list"), 1)
        self.assertEqual(self.calls.count("turn/start"), 1)
        self.assertEqual(len(self.connections), 2)
        self.assertFalse(self.pool._catalog_waiters)

    def test_connection_eof(self):
        self.socket_loop.loop.call_soon_threadsafe(self.connections[0].reader.feed_eof)
        self.assert_withdrawn()

    def test_app_server_eof(self):
        self.socket_loop.loop.call_soon_threadsafe(self.pool.app.stdout.feed_eof)
        self.assert_withdrawn(75, "app_server_error")

    def test_interrupt_pending_lease(self):
        stop = self.runner.interrupt_turn(pool_instance_id=self.pool.pool_instance_id, lease_id="job",
                                          generation=1, request_id="request", attempt_id="one")
        self.assertTrue(stop.proves_unstarted(self.identity))
        self.assert_withdrawn()

    def test_drain_cancels_refresh(self):
        self.socket_loop.loop.call_soon_threadsafe(self.pool.stop)
        self.assert_withdrawn(75, "pool_draining")
        self.transport.pools[self.config].result(2)
        self.assertTrue(self.pool._catalog_refresh_task.cancelled())

    def test_cancel_wins_when_refresh_also_completes(self):
        def finish():
            self.release.set()
            self.connections[0].reader.feed_data(b'{"action":"cancel"}\n')

        self.socket_loop.loop.call_soon_threadsafe(finish)
        self.assert_withdrawn()
        self.assertTrue(self.pool._catalog_refresh_task.done())


class RunnerCatalogTests(LiveRunnerTestBase):
    subprocess_app_server = False

    def test_runtime_service_tier_fallback_to_fast(self) -> None:
        self.use_rejection_fixture()
        # End-to-end runtime fallback across thread/start, turn/start, and turn/completed, plus warm-pool caching.
        first = self.runner.run_turn(replace(self.request, model="reject-thread-ultrafast", prompt="Thread fallback"))
        self.assertTrue(first.ok, first)
        self.assertEqual((first.metrics["requested_tier"], first.metrics["resolved_tier"]), ("fast", "fast"))
        second = self.runner.run_turn(replace(self.request, model="reject-thread-ultrafast", prompt="Cached fast"))
        self.assertTrue(second.ok, second)
        self.assertEqual((second.metrics["requested_tier"], second.metrics["resolved_tier"]), ("fast", "fast"))
        thread_starts = [e for e in self.log("thread/start") if e.get("model") == "reject-thread-ultrafast"]
        self.assertEqual([e.get("serviceTier") for e in thread_starts], ["ultrafast", "fast", "fast"])

        turn_start_fallback = self.runner.run_turn(
            replace(self.request, model="turn-start-model", prompt="Reject turn start ultrafast"),
        )
        self.assertTrue(turn_start_fallback.ok, turn_start_fallback)
        self.assertEqual(turn_start_fallback.metrics["requested_tier"], "fast")

        completed_fallback = self.runner.run_turn(
            replace(self.request, model="turn-complete-model", prompt="Fail completed ultrafast"),
        )
        self.assertTrue(completed_fallback.ok, completed_fallback)
        self.assertEqual(completed_fallback.metrics["requested_tier"], "fast")

        non_tier_failure = self.runner.run_turn(
            replace(self.request, model="non-tier-model", prompt="Fail completed non-tier"),
        )
        self.assertEqual((non_tier_failure.ok, non_tier_failure.reason), (False, "turn_failed"))
        non_tier_starts = [e for e in self.log("turn/start") if e["input"][0]["text"] == "Fail completed non-tier"]
        self.assertEqual([e.get("serviceTier") for e in non_tier_starts], ["ultrafast"])

        # Silent server drop of ultrafast (serviceTier: null on thread/start) immediately degrades turn/start to fast and caches it.
        silent_first = self.runner.run_turn(replace(self.request, model="silent-drop-ultrafast", prompt="Silent drop 1"))
        silent_second = self.runner.run_turn(replace(self.request, model="silent-drop-ultrafast", prompt="Silent drop 2"))
        self.assertTrue(silent_first.ok and silent_second.ok)
        self.assertEqual((silent_first.metrics["requested_tier"], silent_second.metrics["requested_tier"]), ("fast", "fast"))
        self.assertEqual(
            [e.get("serviceTier") for e in self.log("thread/start") if e.get("model") == "silent-drop-ultrafast"],
            ["ultrafast", "fast"],
        )
        self.assertEqual(
            [e.get("serviceTier") for e in self.log("turn/start") if e["input"][0]["text"].startswith("Silent drop ")],
            ["fast", "fast"],
        )

        # Catalog-driven pre-selection on a fresh pool: fast-only model never attempts ultrafast.
        self.assertTrue(self.runner.drain_pool(5))
        catalog_json = json.dumps([
            {"id": "cat-ultra", "model": "cat-ultra", "isDefault": False, "serviceTiers": [{"id": "ultrafast", "name": "U", "description": ""}]},
            {"id": "cat-fast", "model": "cat-fast", "isDefault": False, "serviceTiers": [{"id": "fast", "name": "F", "description": ""}]},
            {"id": "cat-default", "model": "cat-default", "isDefault": False, "serviceTiers": [{"id": "default", "name": "D", "description": ""}]},
        ])
        with patch.dict(os.environ, {"FAKE_CODEX_MODELS_JSON": catalog_json}), patch(
            "boxes.codex_runner.daemon.MODEL_CATALOG_OFFLINE_RETRY_DELAY_SEC", 0,
        ):
            res_ultra = self.runner.run_turn(replace(self.request, model="cat-ultra", prompt="Cat ultra"))
            res_fast = self.runner.run_turn(replace(self.request, model="cat-fast", prompt="Cat fast"))
            res_std = self.runner.run_turn(replace(self.request, model="cat-default", prompt="Cat std"))
        self.assertTrue(res_ultra.ok and res_fast.ok and res_std.ok)
        self.assertEqual(res_ultra.metrics["requested_tier"], "ultrafast")
        self.assertEqual((res_fast.metrics["requested_tier"], res_fast.metrics["resolved_tier"]), ("fast", "fast"))
        self.assertNotIn("requested_tier", res_std.metrics)
        cat_starts = {
            e["model"]: [x.get("serviceTier") for x in self.log("thread/start") if x.get("model") == e["model"]]
            for e in self.log("thread/start")
            if e.get("model") in ("cat-ultra", "cat-fast", "cat-default")
        }
        self.assertEqual(cat_starts, {"cat-ultra": ["ultrafast"], "cat-fast": ["fast"], "cat-default": [None]})


def _catalog_response(*tiers: str, additional_speed_tiers: tuple[str, ...] = ()) -> dict:
    model = {
        "id": "catalog-model",
        "model": "catalog-model",
        "isDefault": True,
        "serviceTiers": [{"id": tier, "name": tier, "description": ""} for tier in tiers],
    }
    if additional_speed_tiers:
        model["additionalSpeedTiers"] = list(additional_speed_tiers)
    return {"data": [model], "nextCursor": None}


class CatalogUnitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.config = Path(self.enterContext(TemporaryDirectory())).resolve() / "runtime"

    def _make_pool(self, *, home: Path | None = None) -> Pool:
        pool = Pool(self.config, {"codex": "codex", "snapshot_root": "s", "proxy_digest": "p"}, {})
        self.assertEqual(pool.catalog_timeout_sec, MODEL_CATALOG_TIMEOUT_SEC)
        pool.home = home
        return pool

    def test_service_tier_catalog_selection(self) -> None:
        profile_home = self.config.parent
        (profile_home / "config.toml").write_text(
            'model = "top-model"\n'
            'model_reasoning_effort = "medium"\n'
            'profile = "fastlane"\n'
            '[profiles.fastlane]\n'
            'model = "profile-model"\n'
            'model_reasoning_effort = "xhigh"\n',
            encoding="utf-8",
        )
        self.assertEqual(inherited_model(profile_home), "profile-model")
        self.assertEqual(inherited_effort(profile_home), "xhigh")

        tiers_map, catalog_default = parse_model_catalog([
            {
                "id": "m-ultra", "model": "m-ultra", "isDefault": False,
                "serviceTiers": [{"id": "ultrafast", "name": "Ultra", "description": ""}, {"id": "fast", "name": "Fast", "description": ""}],
            },
            {
                "id": "m-fast", "model": "m-fast", "isDefault": True,
                "serviceTiers": [{"id": "fast", "name": "Fast", "description": ""}],
            },
            {
                "id": "m-std", "model": "m-std", "isDefault": False,
                "serviceTiers": [{"id": "default", "name": "Default", "description": ""}],
            },
        ])
        self.assertEqual(catalog_default, "m-fast")
        self.assertEqual(resolve_service_tier_candidates(None, None, {}, {}), DEFAULT_SERVICE_TIER_PREFERENCE)
        preference = ("ultrafast", "fast")
        self.assertEqual(resolve_service_tier_candidates(None, "m-ultra", tiers_map, {}, preference), ("ultrafast", "fast"))
        self.assertEqual(resolve_service_tier_candidates(None, "m-fast", tiers_map, {}, preference), ("fast",))
        self.assertEqual(resolve_service_tier_candidates(None, "m-std", tiers_map, {}, preference), ())
        self.assertEqual(resolve_service_tier_candidates("default", "m-ultra", tiers_map, {}, preference), ("default",))
        self.assertEqual(resolve_service_tier_candidates(None, "m", {"m": frozenset({"standard", "priority"})},
                                                         {}, ("fast", "default")), ("fast", "default"))
        self.assertFalse(should_fallback_service_tier("invalid default model", "default", ("flex",)))
        self.assertTrue(should_fallback_service_tier("service tier unsupported", "flex", ("default",)))
        self.assertTrue(was_service_tier_silently_dropped({"serviceTier": None}, "fast", ("flex",)))
        self.assertEqual(normalize_service_tier("priority"), "fast")
        self.assertTrue(should_fallback_service_tier("service_tier ultrafast unsupported", "ultrafast", ("fast",)))
        self.assertFalse(should_fallback_service_tier("context window exceeded", "ultrafast", ("fast",)))
        self.assertFalse(should_fallback_service_tier("service_tier fast unsupported", "fast", ()))
        self.assertTrue(was_service_tier_silently_dropped({"serviceTier": None}, "ultrafast", ("fast",)))
        self.assertFalse(was_service_tier_silently_dropped({}, "ultrafast", ("fast",)))
        self.assertFalse(was_service_tier_silently_dropped({"serviceTier": "ultrafast"}, "ultrafast", ("fast",)))

    async def test_pool_fallback_ttl_and_model_catalog_retry_recovery(self) -> None:
        pool = self._make_pool()
        pool._record_unsupported_tier("catalog-model", "ultrafast", now=100.0)
        self.assertEqual(pool.active_unsupported_tiers(now=219.0), {"catalog-model": {"ultrafast"}})
        self.assertEqual(pool.active_unsupported_tiers(now=220.0), {})
        self.assertNotIn("catalog-model", pool.unsupported_tiers)

        # Cold-start TimeoutError retries after cooldown and clears transient fallback for catalog-confirmed model.
        pool._record_unsupported_tier("catalog-model", "ultrafast", now=time.monotonic())
        pool._record_unsupported_tier("other-model", "ultrafast", now=time.monotonic())
        calls: list[str] = []

        async def retry_success(method: str, _params: dict, timeout: float | None = None) -> dict:
            calls.append(method)
            if len(calls) == 1:
                raise TimeoutError("cold start catalog timeout")
            return _catalog_response("ultrafast", "fast")

        pool.app.call = retry_success
        await pool._ensure_model_catalog()
        self.assertFalse(pool._catalog_loaded)
        self.assertFalse(pool._catalog_unsupported)
        self.assertEqual(len(calls), 1)
        # Still within cooldown -> skips duplicate RPC.
        await pool._ensure_model_catalog()
        self.assertEqual(len(calls), 1)
        # Simulate cooldown elapsed -> retries, loads catalog, clears catalog-model transient entry.
        pool._last_catalog_attempt = time.monotonic() - (pool.catalog_retry_cooldown_sec + 1.0)
        await pool._ensure_model_catalog()
        self.assertEqual(len(calls), 2)
        self.assertTrue(pool._catalog_loaded)
        self.assertEqual(pool.model_tiers["catalog-model"], frozenset({"ultrafast", "fast"}))
        self.assertNotIn("catalog-model", pool.unsupported_tiers)
        self.assertIn("other-model", pool.unsupported_tiers)

        # Method-not-found stops future model/list retries cleanly.
        unsupported_pool = self._make_pool()
        rpc_calls: list[str] = []

        async def method_not_found(method: str, _params: dict, timeout: float | None = None) -> dict:
            rpc_calls.append(method)
            raise RpcRejected({"code": -32601, "message": "Unknown method"})

        unsupported_pool.app.call = method_not_found
        await unsupported_pool._ensure_model_catalog()
        self.assertTrue(unsupported_pool._catalog_unsupported)
        self.assertFalse(unsupported_pool._catalog_loaded)
        unsupported_pool._last_catalog_attempt = 0.0
        await unsupported_pool._ensure_model_catalog()
        self.assertEqual(len(rpc_calls), 1)

    async def test_degraded_model_catalog_refreshes_after_ttl_and_clears_stale_models_cache(self) -> None:
        source_home = self.config.parent / "source-home"
        source_home.mkdir()
        (source_home / "config.toml").write_text('model = "native-default-model"\n', encoding="utf-8")
        self.enterContext(patch.dict(os.environ, HOME=str(self.config.parent), CODEX_HOME=str(source_home)))
        stale_home = self.config / "codex-home"
        stale_home.mkdir(parents=True, exist_ok=True)
        cache_path = stale_home / "models_cache.json"
        preferred = DEFAULT_SERVICE_TIER_PREFERENCE[0]
        other = next(tier for tier in VALID_SERVICE_TIERS if tier != preferred)
        healthy_cache = json.dumps({"models": [
            {"slug": "native-default-model", "additional_speed_tiers": [preferred]},
        ]})
        cache_path.write_text(healthy_cache, encoding="utf-8")
        prepared = prepare_home(self.config, {}, ())
        self.assertEqual(prepared, stale_home)
        self.assertTrue(cache_path.exists())

        cache_path.write_text(json.dumps({"models": [
            {"slug": "native-default-model", "additional_speed_tiers": [other]},
        ]}), encoding="utf-8")
        prepare_home(self.config, {}, ())
        self.assertFalse(cache_path.exists())

        # Corrupt cache is also pruned on startup.
        cache_path.write_text("{broken-json", encoding="utf-8")
        prepare_home(self.config, {}, ())
        self.assertFalse(cache_path.exists())

        pool = self._make_pool(home=stale_home)
        pool.catalog_retry_cooldown_sec = 10.0
        pool.catalog_refresh_ttl_sec = 60.0
        fetch_count = 0

        async def degraded_then_restored(method: str, _params: dict, timeout: float | None = None) -> dict:
            nonlocal fetch_count
            self.assertEqual(method, "model/list")
            fetch_count += 1
            if fetch_count == 1:
                cache_path.write_text('{"stale":true}', encoding="utf-8")
                return _catalog_response(other)
            # Refresh must remove stale models_cache.json before calling app-server model/list.
            self.assertFalse(cache_path.exists())
            cache_path.write_text(healthy_cache, encoding="utf-8")
            return _catalog_response(preferred)

        pool.app.call = degraded_then_restored
        await pool._ensure_model_catalog(effective_model="catalog-model")
        self.assertEqual(fetch_count, 1)
        self.assertEqual(pool.model_tiers["catalog-model"], frozenset({other}))
        self.assertTrue(cache_path.exists())

        # Before TTL expires, do not re-fetch degraded catalog.
        await pool._ensure_model_catalog(effective_model="catalog-model")
        self.assertEqual(fetch_count, 1)

        # Once TTL expires, unlink models_cache.json and refresh catalog -> preferred tier restored.
        past = time.monotonic() - (pool.catalog_refresh_ttl_sec + 1.0)
        pool._catalog_loaded_at = past
        pool._last_catalog_attempt = past
        await pool._ensure_model_catalog(effective_model="catalog-model")
        self.assertEqual(fetch_count, 2)
        self.assertIn(preferred, pool.model_tiers["catalog-model"])

        # Once preferred tier is confirmed, TTL expiry must NOT trigger redundant refreshes.
        pool._catalog_loaded_at = past
        pool._last_catalog_attempt = past
        await pool._ensure_model_catalog(effective_model="catalog-model")
        self.assertEqual(fetch_count, 2)

    async def test_offline_bundled_fallback_retries_once_on_cold_start_and_uses_short_cooldown(self) -> None:
        home = self.config / "offline-home"
        home.mkdir(parents=True, exist_ok=True)
        cache_path = home / "models_cache.json"

        preferred = DEFAULT_SERVICE_TIER_PREFERENCE[0]
        other = next(tier for tier in VALID_SERVICE_TIERS if tier != preferred)
        healthy = json.dumps({"models": [{"slug": "catalog-model", "additional_speed_tiers": [preferred]}]})

        # Case 1: cold-start hits offline bundled fallback (no models_cache.json), single immediate retry succeeds.
        pool1 = self._make_pool(home=home)
        pool1.catalog_offline_retry_delay_sec = 0.0
        calls1 = 0

        async def recover_on_cold_retry(method: str, _params: dict, timeout: float | None = None) -> dict:
            nonlocal calls1
            calls1 += 1
            if calls1 == 1:
                return _catalog_response(other)
            cache_path.write_text(healthy, encoding="utf-8")
            return _catalog_response(preferred)

        pool1.app.call = recover_on_cold_retry
        await pool1._ensure_model_catalog(effective_model="catalog-model")
        self.assertEqual(calls1, 2)
        self.assertTrue(pool1._catalog_loaded)
        self.assertIn(preferred, pool1.model_tiers["catalog-model"])

        # Case 2: both initial and cold retry hit offline fallback -> stays unloaded and retries after 15s cooldown (not 120s TTL).
        cache_path.unlink(missing_ok=True)
        pool2 = self._make_pool(home=home)
        pool2.catalog_offline_retry_delay_sec = 0.0
        pool2.catalog_retry_cooldown_sec = 15.0
        pool2.catalog_refresh_ttl_sec = 120.0
        calls2 = 0

        async def recover_after_short_cooldown(method: str, _params: dict, timeout: float | None = None) -> dict:
            nonlocal calls2
            calls2 += 1
            if calls2 <= 2:
                return _catalog_response(other)
            cache_path.write_text(healthy, encoding="utf-8")
            return _catalog_response(preferred)

        pool2.app.call = recover_after_short_cooldown
        await pool2._ensure_model_catalog(effective_model="catalog-model")
        self.assertEqual(calls2, 2)
        self.assertFalse(pool2._catalog_loaded)
        self.assertEqual(pool2.model_tiers["catalog-model"], frozenset({other}))
        # Advance only past 15s short cooldown (well under 120s TTL).
        pool2._last_catalog_attempt = time.monotonic() - 16.0
        await pool2._ensure_model_catalog(effective_model="catalog-model")
        self.assertEqual(calls2, 3)
        self.assertTrue(pool2._catalog_loaded)
        self.assertIn(preferred, pool2.model_tiers["catalog-model"])


if __name__ == "__main__":
    unittest.main()
