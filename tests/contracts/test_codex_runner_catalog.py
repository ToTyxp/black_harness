"""Model catalog refresh and service tier fallback contracts."""

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from boxes.codex_runner.app_server import RpcRejected
from boxes.codex_runner.daemon import Pool, parse_model_catalog
from boxes.codex_runner.home import inherited_effort, inherited_model, prepare_home
from boxes.codex_runner.turn import (
    normalize_service_tier, resolve_service_tier_candidates, should_fallback_service_tier,
    was_service_tier_silently_dropped,
)
from tests.contracts._codex_runner_test_base import LiveRunnerTestBase


class RunnerCatalogTests(LiveRunnerTestBase):
    subprocess_app_server = False

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.async_runner = cls.enterClassContext(asyncio.Runner())

    def test_service_tier_catalog_selection_and_runtime_fallback_to_fast(self) -> None:
        # Pure helper contracts: profile inheritance, catalog parsing, and fallback predicate.
        with TemporaryDirectory() as scratch:
            profile_home = Path(scratch)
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
        self.assertEqual(resolve_service_tier_candidates(None, "m-ultra", tiers_map, {}), ("ultrafast", "fast"))
        self.assertEqual(resolve_service_tier_candidates(None, "m-fast", tiers_map, {}), ("fast",))
        self.assertEqual(resolve_service_tier_candidates(None, "m-std", tiers_map, {}), ())
        self.assertEqual(resolve_service_tier_candidates("default", "m-ultra", tiers_map, {}), ("default",))
        self.assertEqual(normalize_service_tier("priority"), "fast")
        self.assertTrue(should_fallback_service_tier("service_tier ultrafast unsupported", "ultrafast", ("fast",)))
        self.assertFalse(should_fallback_service_tier("context window exceeded", "ultrafast", ("fast",)))
        self.assertFalse(should_fallback_service_tier("service_tier fast unsupported", "fast", ()))
        self.assertTrue(was_service_tier_silently_dropped({"serviceTier": None}, "ultrafast", ("fast",)))
        self.assertFalse(was_service_tier_silently_dropped({}, "ultrafast", ("fast",)))
        self.assertFalse(was_service_tier_silently_dropped({"serviceTier": "ultrafast"}, "ultrafast", ("fast",)))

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

    def test_pool_fallback_ttl_and_model_catalog_retry_recovery(self) -> None:
        pool = Pool(self.config, {"codex": "codex", "snapshot_root": "s", "proxy_digest": "p"}, {})
        pool._record_unsupported_tier("gpt-6.2-sol", "ultrafast", now=100.0)
        self.assertEqual(pool.active_unsupported_tiers(now=219.0), {"gpt-6.2-sol": {"ultrafast"}})
        self.assertEqual(pool.active_unsupported_tiers(now=220.0), {})
        self.assertNotIn("gpt-6.2-sol", pool.unsupported_tiers)

        # Cold-start TimeoutError retries after cooldown and clears transient fallback for catalog-confirmed model.
        pool._record_unsupported_tier("gpt-6.2-sol", "ultrafast", now=time.monotonic())
        pool._record_unsupported_tier("other-model", "ultrafast", now=time.monotonic())
        calls: list[str] = []

        async def retry_success(method: str, _params: dict, timeout: float | None = None) -> dict:
            calls.append(method)
            if len(calls) == 1:
                raise TimeoutError("cold start catalog timeout")
            return {
                "data": [{
                    "id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True,
                    "serviceTiers": [{"id": "ultrafast", "name": "U", "description": ""}, {"id": "fast", "name": "F", "description": ""}],
                }],
                "nextCursor": None,
            }

        async def exercise_retry() -> None:
            pool.app.call = retry_success
            await pool._ensure_model_catalog()
            self.assertFalse(pool._catalog_loaded)
            self.assertFalse(pool._catalog_unsupported)
            self.assertEqual(len(calls), 1)
            # Still within cooldown -> skips duplicate RPC.
            await pool._ensure_model_catalog()
            self.assertEqual(len(calls), 1)
            # Simulate cooldown elapsed -> retries, loads catalog, clears gpt-6.2-sol transient entry.
            pool._last_catalog_attempt = time.monotonic() - (pool.catalog_retry_cooldown_sec + 1.0)
            await pool._ensure_model_catalog()
            self.assertEqual(len(calls), 2)
            self.assertTrue(pool._catalog_loaded)
            self.assertEqual(pool.model_tiers["gpt-6.2-sol"], frozenset({"ultrafast", "fast"}))
            self.assertNotIn("gpt-6.2-sol", pool.unsupported_tiers)
            self.assertIn("other-model", pool.unsupported_tiers)

        self.async_runner.run(exercise_retry())

        # Method-not-found stops future model/list retries cleanly.
        unsupported_pool = Pool(self.config, {"codex": "codex", "snapshot_root": "s", "proxy_digest": "p"}, {})
        rpc_calls: list[str] = []

        async def method_not_found(method: str, _params: dict, timeout: float | None = None) -> dict:
            rpc_calls.append(method)
            raise RpcRejected({"code": -32601, "message": "Unknown method"})

        async def exercise_unsupported() -> None:
            unsupported_pool.app.call = method_not_found
            await unsupported_pool._ensure_model_catalog()
            self.assertTrue(unsupported_pool._catalog_unsupported)
            self.assertFalse(unsupported_pool._catalog_loaded)
            unsupported_pool._last_catalog_attempt = 0.0
            await unsupported_pool._ensure_model_catalog()
            self.assertEqual(len(rpc_calls), 1)

        self.async_runner.run(exercise_unsupported())

    def test_degraded_model_catalog_refreshes_after_ttl_and_clears_stale_models_cache(self) -> None:
        stale_home = self.config / "codex-home"
        stale_home.mkdir(parents=True, exist_ok=True)
        cache_path = stale_home / "models_cache.json"
        # Healthy cache with ultrafast for the inherited default model is preserved across restarts.
        healthy_cache = json.dumps({
            "models": [
                {
                    "slug": "native-default-model",
                    "additional_speed_tiers": ["fast", "ultrafast"],
                    "service_tiers": [{"id": "priority"}, {"id": "ultrafast"}],
                },
                {
                    "slug": "gpt-6.2-sol",
                    "additional_speed_tiers": ["fast", "ultrafast"],
                    "service_tiers": [{"id": "priority"}, {"id": "ultrafast"}],
                },
            ],
        })
        cache_path.write_text(healthy_cache, encoding="utf-8")
        prepared = prepare_home(self.config, {}, ())
        self.assertEqual(prepared, stale_home)
        self.assertTrue(cache_path.exists())

        # Degraded cache (missing ultrafast for inherited model) is pruned on startup.
        cache_path.write_text('{"models":[{"slug":"native-default-model","additional_speed_tiers":["fast"]}]}', encoding="utf-8")
        prepare_home(self.config, {}, ())
        self.assertFalse(cache_path.exists())

        # Corrupt cache is also pruned on startup.
        cache_path.write_text("{broken-json", encoding="utf-8")
        prepare_home(self.config, {}, ())
        self.assertFalse(cache_path.exists())

        pool = Pool(self.config, {"codex": "codex", "snapshot_root": "s", "proxy_digest": "p"}, {})
        pool.home = stale_home
        pool.catalog_retry_cooldown_sec = 10.0
        pool.catalog_refresh_ttl_sec = 60.0
        fetch_count = 0

        async def degraded_then_restored(method: str, _params: dict, timeout: float | None = None) -> dict:
            nonlocal fetch_count
            self.assertEqual(method, "model/list")
            fetch_count += 1
            if fetch_count == 1:
                cache_path.write_text('{"stale":true}', encoding="utf-8")
                return {
                    "data": [{
                        "id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True,
                        "serviceTiers": [{"id": "priority", "name": "Fast", "description": ""}],
                        "additionalSpeedTiers": ["fast"],
                    }],
                    "nextCursor": None,
                }
            # Refresh must remove stale models_cache.json before calling app-server model/list.
            self.assertFalse(cache_path.exists())
            cache_path.write_text(healthy_cache, encoding="utf-8")
            return {
                "data": [{
                    "id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True,
                    "serviceTiers": [
                        {"id": "priority", "name": "Fast", "description": ""},
                        {"id": "ultrafast", "name": "Ultrafast", "description": ""},
                    ],
                    "additionalSpeedTiers": ["fast", "ultrafast"],
                }],
                "nextCursor": None,
            }

        async def exercise_degraded_recovery() -> None:
            pool.app.call = degraded_then_restored
            await pool._ensure_model_catalog(effective_model="gpt-6.2-sol")
            self.assertEqual(fetch_count, 1)
            self.assertEqual(pool.model_tiers["gpt-6.2-sol"], frozenset({"priority", "fast"}))
            self.assertTrue(cache_path.exists())

            # Before TTL expires, do not re-fetch degraded catalog.
            await pool._ensure_model_catalog(effective_model="gpt-6.2-sol")
            self.assertEqual(fetch_count, 1)

            # Once TTL expires, unlink models_cache.json and refresh catalog -> ultrafast restored.
            past = time.monotonic() - (pool.catalog_refresh_ttl_sec + 1.0)
            pool._catalog_loaded_at = past
            pool._last_catalog_attempt = past
            await pool._ensure_model_catalog(effective_model="gpt-6.2-sol")
            self.assertEqual(fetch_count, 2)
            self.assertIn("ultrafast", pool.model_tiers["gpt-6.2-sol"])

            # Once preferred ultrafast tier is confirmed, TTL expiry must NOT trigger redundant refreshes.
            pool._catalog_loaded_at = past
            pool._last_catalog_attempt = past
            await pool._ensure_model_catalog(effective_model="gpt-6.2-sol")
            self.assertEqual(fetch_count, 2)

        self.async_runner.run(exercise_degraded_recovery())

    def test_offline_bundled_fallback_retries_once_on_cold_start_and_uses_short_cooldown(self) -> None:
        home = self.config / "offline-home"
        home.mkdir(parents=True, exist_ok=True)
        cache_path = home / "models_cache.json"

        # Case 1: cold-start hits offline bundled fallback (no models_cache.json), single immediate retry succeeds.
        pool1 = Pool(self.config, {"codex": "codex", "snapshot_root": "s", "proxy_digest": "p"}, {})
        pool1.home = home
        pool1.catalog_offline_retry_delay_sec = 0.0
        calls1 = 0

        async def recover_on_cold_retry(method: str, _params: dict, timeout: float | None = None) -> dict:
            nonlocal calls1
            calls1 += 1
            if calls1 == 1:
                return {
                    "data": [{"id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True,
                              "serviceTiers": [{"id": "priority", "name": "Fast", "description": ""}]}],
                    "nextCursor": None,
                }
            cache_path.write_text('{"models":[{"slug":"gpt-6.2-sol","additional_speed_tiers":["fast","ultrafast"]}]}', encoding="utf-8")
            return {
                "data": [{"id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True,
                          "serviceTiers": [{"id": "priority", "name": "Fast", "description": ""},
                                           {"id": "ultrafast", "name": "Ultrafast", "description": ""}]}],
                "nextCursor": None,
            }

        async def run_case1() -> None:
            pool1.app.call = recover_on_cold_retry
            await pool1._ensure_model_catalog(effective_model="gpt-6.2-sol")
            self.assertEqual(calls1, 2)
            self.assertTrue(pool1._catalog_loaded)
            self.assertIn("ultrafast", pool1.model_tiers["gpt-6.2-sol"])

        self.async_runner.run(run_case1())

        # Case 2: both initial and cold retry hit offline fallback -> stays unloaded and retries after 15s cooldown (not 120s TTL).
        cache_path.unlink(missing_ok=True)
        pool2 = Pool(self.config, {"codex": "codex", "snapshot_root": "s", "proxy_digest": "p"}, {})
        pool2.home = home
        pool2.catalog_offline_retry_delay_sec = 0.0
        pool2.catalog_retry_cooldown_sec = 15.0
        pool2.catalog_refresh_ttl_sec = 120.0
        calls2 = 0

        async def recover_after_short_cooldown(method: str, _params: dict, timeout: float | None = None) -> dict:
            nonlocal calls2
            calls2 += 1
            if calls2 <= 2:
                return {
                    "data": [{"id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True,
                              "serviceTiers": [{"id": "priority", "name": "Fast", "description": ""}]}],
                    "nextCursor": None,
                }
            cache_path.write_text('{"models":[{"slug":"gpt-6.2-sol","additional_speed_tiers":["fast","ultrafast"]}]}', encoding="utf-8")
            return {
                "data": [{"id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True,
                          "serviceTiers": [{"id": "priority", "name": "Fast", "description": ""},
                                           {"id": "ultrafast", "name": "Ultrafast", "description": ""}]}],
                "nextCursor": None,
            }

        async def run_case2() -> None:
            pool2.app.call = recover_after_short_cooldown
            await pool2._ensure_model_catalog(effective_model="gpt-6.2-sol")
            self.assertEqual(calls2, 2)
            self.assertFalse(pool2._catalog_loaded)
            self.assertEqual(pool2.model_tiers["gpt-6.2-sol"], frozenset({"priority"}))
            # Advance only past 15s short cooldown (well under 120s TTL).
            pool2._last_catalog_attempt = time.monotonic() - 16.0
            await pool2._ensure_model_catalog(effective_model="gpt-6.2-sol")
            self.assertEqual(calls2, 3)
            self.assertTrue(pool2._catalog_loaded)
            self.assertIn("ultrafast", pool2.model_tiers["gpt-6.2-sol"])

        self.async_runner.run(run_case2())


if __name__ == "__main__":
    unittest.main()
