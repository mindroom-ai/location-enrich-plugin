# ruff: noqa: INP001
"""Behavior tests for location-enrich plugin."""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import UTC, datetime, timedelta
from functools import partial
from importlib import util
from pathlib import Path
from types import ModuleType, SimpleNamespace, TracebackType
from unittest.mock import MagicMock

import httpx
import pytest

from mindroom.hooks.decorators import get_hook_metadata
from mindroom.tool_system.plugins import PluginGeneration, dispose_plugins


def _load_hooks_module() -> ModuleType:
    hooks_path = Path(__file__).resolve().parents[1] / "hooks.py"
    module_name = "mindroom_test_location_enrich_hooks"
    spec = util.spec_from_file_location(module_name, hooks_path)
    assert spec is not None
    assert spec.loader is not None
    module = util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


hooks = _load_hooks_module()


def test_hook_metadata_matches_manifest_contract() -> None:
    """Hook should stay registered for message enrichment."""
    metadata = get_hook_metadata(hooks.location_enrich)

    assert metadata is not None
    assert metadata.event_name == "message:enrich"
    assert metadata.hook_name == "location-enrich"
    assert metadata.timeout_ms == 1200


def test_fresh_driving_fix_builds_home_aware_enrichment() -> None:
    """Fresh fixes should expose movement and known-place context."""
    now = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
    fix = hooks.LocationFix(
        latitude=37.7749,
        longitude=-122.4194,
        velocity=20.0,
        altitude=15.2,
        timestamp=int((now - timedelta(seconds=12)).timestamp()),
    )
    places = [hooks.KnownPlace(name="Home", latitude=37.7749, longitude=-122.4194)]

    [item] = hooks.build_location_enrichment(fix=fix, places=places, now=now)

    assert item.key == "location"
    assert item.persist is False
    assert item.minimal_required is True
    assert "status: fresh" in item.text
    assert "movement_state: driving" in item.text
    assert "nearby_place: Home" in item.text
    assert "at_home: true" in item.text
    assert "altitude_m: 15" in item.text
    assert "prefer voice replies" in item.text


def test_stale_fix_is_labeled_without_movement_advice() -> None:
    """Old fixes should warn callers instead of suggesting movement behavior."""
    now = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
    fix = hooks.LocationFix(
        latitude=37.7749,
        longitude=-122.4194,
        velocity=20.0,
        timestamp=int((now - timedelta(minutes=31)).timestamp()),
    )

    [item] = hooks.build_location_enrichment(fix=fix, places=[], now=now)

    assert item.persist is False
    assert item.minimal_required is True
    assert "status: stale" in item.text
    assert "may be outdated" in item.text
    assert "movement_state" not in item.text
    assert "suggestion:" not in item.text


@pytest.mark.asyncio
async def test_hook_without_api_key_performs_no_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing credentials should make enrichment a clean no-op."""
    monkeypatch.delenv("DAWARICH_API_KEY", raising=False)
    ctx = SimpleNamespace()

    assert await hooks.location_enrich(ctx) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["cold", "expired", "cancel-first"])
async def test_overlapping_callers_share_active_fetch(monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
    """Callers can share a healthy refresh without sharing cancellation."""
    entered, release = asyncio.Event(), asyncio.Event()
    requests = 0
    timestamp = int(time.time())

    async def point(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"lat": 0, "lon": 0, "timestamp": timestamp})

    url = "http://dawarich.test"
    cache = {}
    if scenario == "expired":
        stale = hooks.LocationFix(latitude=0, longitude=0, timestamp=timestamp - 3600)
        expired = time.monotonic() - hooks.LATEST_FIX_CACHE_TTL_SECONDS - 1
        cache[("test-key", url)] = hooks._LatestFixCacheEntry(expired, stale)
    monkeypatch.setattr(hooks, "_LATEST_FIX_CACHE", cache)
    monkeypatch.setattr(hooks.httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(point)))

    async with asyncio.TaskGroup() as callers:
        first = callers.create_task(hooks.fetch_latest_fix("test-key", dawarich_url=url))
        await asyncio.wait_for(entered.wait(), timeout=1.2)
        second = callers.create_task(hooks.fetch_latest_fix("test-key", dawarich_url=url + "/"))
        await asyncio.sleep(0)  # Let the second caller reach the event-gated fetch before releasing it.
        if scenario == "cancel-first":
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        release.set()

    fix = second.result()
    assert fix is not None
    assert fix.timestamp == timestamp
    if scenario != "cancel-first":
        assert first.result() == fix
    assert await hooks.fetch_latest_fix("test-key", dawarich_url=url) == fix
    assert requests == 1


@pytest.mark.asyncio
async def test_retired_request_cannot_supply_a_late_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    """Host retirement cancels HTTP, but a live caller still gets its fallback."""
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def request(_key: str, _url: str) -> tuple[float, httpx.Response]:
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
        return time.monotonic(), httpx.Response(200, json={"lat": 0, "lon": 0, "timestamp": 1_800_000_000})

    url = "http://dawarich.test"
    stale = hooks.LocationFix(latitude=0, longitude=0, timestamp=1_700_000_000)
    expired = time.monotonic() - hooks.LATEST_FIX_CACHE_TTL_SECONDS - 1
    cache = {("test-key", url): hooks._LatestFixCacheEntry(expired, stale)}
    before = cache.copy()
    monkeypatch.setattr(hooks, "_LATEST_FIX_CACHE", cache)
    monkeypatch.setattr(hooks, "_request_latest_point", request)

    async with asyncio.TaskGroup() as callers:
        caller = callers.create_task(hooks.fetch_latest_fix("test-key", dawarich_url=url))
        await asyncio.wait_for(entered.wait(), timeout=1.2)
        dispose_plugins(PluginGeneration(modules={hooks.__name__: hooks}))
        await asyncio.sleep(0)  # Retirement must send cancellation before the fetch deadline.
        assert cancelled.is_set()

    assert caller.result() == stale
    assert cache == before


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["cached", "empty", "cancelled"])
async def test_hook_does_not_wait_for_http_teardown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scenario: str,
) -> None:
    """A late successful response must neither hold the hook open nor fill the cache."""
    entered, cancelling, release, closed = (asyncio.Event() for _ in range(4))
    requests: list[httpx.Request] = []

    def point(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"lat": 0, "lon": 0, "timestamp": 1_800_000_000})

    class SlowExitClient(httpx.AsyncClient):
        async def __aexit__(
            self,
            exc_type: type[BaseException] | None = None,
            exc_value: BaseException | None = None,
            traceback: TracebackType | None = None,
        ) -> None:
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelling.set()
                await release.wait()
            finally:
                await super().__aexit__(exc_type, exc_value, traceback)
                closed.set()

    url = "http://dawarich.test"
    stale_fix = hooks.LocationFix(latitude=0, longitude=0, timestamp=1_700_000_000)
    expired = time.monotonic() - hooks.LATEST_FIX_CACHE_TTL_SECONDS - 1
    cache = {} if scenario == "empty" else {("test-key", url): hooks._LatestFixCacheEntry(expired, stale_fix)}
    before = cache.copy()
    monkeypatch.setattr(hooks, "_LATEST_FIX_CACHE", cache)
    monkeypatch.setattr(hooks, "DEFAULT_PLACES_PATH", tmp_path / "missing.yaml")
    monkeypatch.setattr(hooks.httpx, "AsyncClient", partial(SlowExitClient, transport=httpx.MockTransport(point)))
    monkeypatch.setenv("DAWARICH_API_KEY", "test-key")
    ctx = SimpleNamespace(settings={"dawarich_url": url}, correlation_id="corr-1", logger=MagicMock())

    async def invoke() -> list[hooks.EnrichmentItem]:
        async with asyncio.timeout(1.2):
            return await hooks.location_enrich(ctx)

    caller = asyncio.create_task(invoke())
    try:
        if scenario == "cancelled":
            await asyncio.wait_for(entered.wait(), timeout=1.2)
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
        elif scenario == "cached":
            [item] = await caller
            assert "status: stale" in item.text
            assert item.persist is False
        else:
            assert await caller == []
            ctx.logger.warning.assert_called_once()

        await asyncio.wait_for(cancelling.wait(), timeout=1.2)
        assert not closed.is_set()
        if scenario == "cached":
            assert await hooks.fetch_latest_fix("test-key", dawarich_url=url + "/") == stale_fix
        assert len(requests) == 1
    finally:
        release.set()
        await asyncio.wait_for(closed.wait(), timeout=1.2)

    assert cache == before
    if scenario == "cached":
        await asyncio.sleep(0)  # Let the request's done callback remove its index entry.
        refreshed = hooks.LocationFix(latitude=0, longitude=0, timestamp=1_800_000_000)
        assert await hooks.fetch_latest_fix("test-key", dawarich_url=url) == refreshed
        assert len(requests) == 2
