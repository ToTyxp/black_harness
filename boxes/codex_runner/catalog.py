"""Model tier decoding and the pool's catalog cache."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
import time

from contracts.policies.model_policy import MODEL_CATALOG_TIMEOUT_SEC
from contracts.ports.runner_contract import (
    MODEL_CATALOG_REFRESH_TTL_SEC, MODEL_CATALOG_RETRY_COOLDOWN_SEC,
    SERVICE_TIER_FALLBACK_TTL_SEC,
)

from ._defaults import MODEL_CATALOG_MAX_PAGES, MODEL_CATALOG_PAGE_SIZE, MODEL_CATALOG_RETRY_RESERVE_SEC
from .app_server import AppServer, RpcRejected
from .home import MODELS_CACHE_FILE
from .model_tiers import PREFERRED_TIER, model_tiers, supports_tier


def is_method_not_found_error(exc: RpcRejected) -> bool:
    if isinstance(exc.error, dict) and exc.error.get("code") == -32601:
        return True
    return "unknown method" in str(exc).lower()


def parse_model_catalog(entries: object) -> tuple[dict[str, frozenset[str]], str | None]:
    tiers_by_model: dict[str, frozenset[str]] = {}
    default_model: str | None = None
    if not isinstance(entries, list):
        return tiers_by_model, default_model
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        names = tuple(
            name.strip()
            for key in ("model", "id")
            if isinstance(name := entry.get(key), str) and name.strip()
        )
        if not names:
            continue
        if entry.get("isDefault") is True and default_model is None:
            default_model = names[0]
        if supported := model_tiers(entry):
            for name in names:
                tiers_by_model[name] = supported
    return tiers_by_model, default_model


class PoolCatalog:
    """Catalog state and refresh policy for a pool's current app-server and native home."""

    app: AppServer
    home: Path | None
    default_model: str | None

    def __init__(self, offline_retry_delay_sec: float) -> None:
        self.catalog_default_model = None
        self.model_tiers: dict[str, frozenset[str]] = {}
        self.unsupported_tiers: dict[str, dict[str, float]] = {}
        self.catalog_timeout_sec = MODEL_CATALOG_TIMEOUT_SEC
        self.catalog_offline_retry_delay_sec = offline_retry_delay_sec
        self.catalog_retry_cooldown_sec = MODEL_CATALOG_RETRY_COOLDOWN_SEC
        self.catalog_refresh_ttl_sec = MODEL_CATALOG_REFRESH_TTL_SEC
        self.fallback_ttl_sec = SERVICE_TIER_FALLBACK_TTL_SEC
        self._catalog_lock = asyncio.Lock()
        self._catalog_refresh_task: asyncio.Task[None] | None = None
        self._catalog_loaded = False
        self._catalog_loaded_at = 0.0
        self._catalog_cold_retry_done = False
        self._catalog_unsupported = False
        self._last_catalog_attempt = 0.0

    def _record_unsupported_tier(self, model_key: str, tier: str, *, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        self.unsupported_tiers.setdefault(model_key, {})[tier] = current + self.fallback_ttl_sec

    def active_unsupported_tiers(self, *, now: float | None = None) -> dict[str, set[str]]:
        current = time.monotonic() if now is None else now
        active: dict[str, set[str]] = {}
        expired_models: list[str] = []
        for model_key, entries in self.unsupported_tiers.items():
            live = {tier: expires for tier, expires in entries.items() if expires > current}
            if live:
                entries.clear()
                entries.update(live)
                active[model_key] = set(live)
            else:
                expired_models.append(model_key)
        for model_key in expired_models:
            self.unsupported_tiers.pop(model_key, None)
        return active

    def _catalog_needs_refresh(self, effective_model: str | None = None, *, now: float | None = None) -> bool:
        """Return whether the catalog must be fetched initially or refreshed after a degraded snapshot TTL."""
        if self._catalog_unsupported:
            return False
        current = time.monotonic() if now is None else now
        # Cooldown prevents another fetch but callers can still join this one.
        refreshing = self._catalog_refresh_task is not None and not self._catalog_refresh_task.done()
        if (not refreshing and self._last_catalog_attempt
                and current - self._last_catalog_attempt < self.catalog_retry_cooldown_sec):
            return False
        if not self._catalog_loaded:
            return True
        target = effective_model or self.default_model or self.catalog_default_model
        if target and supports_tier(self.model_tiers.get(target, ()), PREFERRED_TIER):
            return False
        return (current - self._catalog_loaded_at) >= self.catalog_refresh_ttl_sec

    def _is_offline_bundled_fallback(
        self,
        merged: Mapping[str, frozenset[str]],
        effective_model: str | None = None,
    ) -> bool:
        """Return whether model/list likely served Codex's offline bundled table without writing models_cache.json."""
        if self.home is None or (self.home / MODELS_CACHE_FILE).is_file():
            return False
        target = effective_model or self.default_model or self.catalog_default_model
        if target:
            return not supports_tier(merged.get(target, ()), PREFERRED_TIER)
        return not any(supports_tier(tiers, PREFERRED_TIER) for tiers in merged.values())

    async def _fetch_model_catalog(
        self,
        deadline: float,
    ) -> tuple[dict[str, frozenset[str]], str | None, bool]:
        cursor = None
        merged: dict[str, frozenset[str]] = {}
        default_model = None
        complete = True
        for _ in range(MODEL_CATALOG_MAX_PAGES):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                complete = False
                break
            params: dict[str, object] = {"includeHidden": True, "limit": MODEL_CATALOG_PAGE_SIZE}
            if cursor:
                params["cursor"] = cursor
            try:
                response = await self.app.call("model/list", params, timeout=remaining)
            except RpcRejected as exc:
                if is_method_not_found_error(exc):
                    self._catalog_unsupported = True
                complete = False
                break
            except OSError:
                complete = False
                break
            page_tiers, page_default = parse_model_catalog(response.get("data"))
            merged.update(page_tiers)
            if default_model is None and page_default is not None:
                default_model = page_default
            next_cursor = response.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        return merged, default_model, complete

    async def _ensure_model_catalog(
        self, *, effective_model: str | None = None,
        abort_wait: Callable[[asyncio.Task[None]], Awaitable[None]] | None = None,
    ) -> None:
        if not self._catalog_needs_refresh(effective_model):
            return
        task = self._catalog_refresh_task
        if task is None or task.done():
            task = asyncio.create_task(self._refresh_model_catalog(effective_model=effective_model))
            self._catalog_refresh_task = task
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        if abort_wait is None:
            await asyncio.shield(task)
        else:
            await abort_wait(task)

    async def _close_catalog_refresh(self) -> None:
        task = self._catalog_refresh_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _refresh_model_catalog(self, *, effective_model: str | None = None) -> None:
        async with self._catalog_lock:
            now = time.monotonic()
            if not self._catalog_needs_refresh(effective_model, now=now):
                return
            if self._catalog_loaded and self.home is not None:
                (self.home / MODELS_CACHE_FILE).unlink(missing_ok=True)
            self._last_catalog_attempt = now
            deadline = now + self.catalog_timeout_sec
            merged, default_model, complete = await self._fetch_model_catalog(deadline)
            if (
                complete
                and merged
                and not self._catalog_loaded
                and not self._catalog_cold_retry_done
                and self._is_offline_bundled_fallback(merged, effective_model or default_model)
            ):
                self._catalog_cold_retry_done = True
                remaining = deadline - time.monotonic()
                if remaining > MODEL_CATALOG_RETRY_RESERVE_SEC:
                    delay = min(self.catalog_offline_retry_delay_sec, remaining - MODEL_CATALOG_RETRY_RESERVE_SEC)
                    if delay > 0:
                        await asyncio.sleep(delay)
                    retry_merged, retry_default, retry_complete = await self._fetch_model_catalog(deadline)
                    if retry_merged:
                        merged = retry_merged
                        if retry_default is not None:
                            default_model = retry_default
                        complete = retry_complete
            if merged:
                self.model_tiers = merged
                # Clear transient cold-start fallback entries once catalog confirms capability.
                for model_key, supported in merged.items():
                    if model_key in self.unsupported_tiers:
                        for tier in tuple(self.unsupported_tiers[model_key]):
                            if supports_tier(supported, tier):
                                self.unsupported_tiers[model_key].pop(tier, None)
                        if not self.unsupported_tiers[model_key]:
                            self.unsupported_tiers.pop(model_key, None)
                offline_fallback = self._is_offline_bundled_fallback(merged, effective_model or default_model)
                if complete and not offline_fallback:
                    self._catalog_loaded = True
                    self._catalog_loaded_at = time.monotonic()
            if default_model is not None:
                self.catalog_default_model = default_model
