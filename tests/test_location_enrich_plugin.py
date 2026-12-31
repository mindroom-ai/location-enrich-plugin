# ruff: noqa: INP001
"""Behavior tests for location-enrich plugin."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import util
from pathlib import Path
from threading import Thread
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
from structlog.testing import capture_logs

from mindroom.hooks.decorators import get_hook_metadata
from mindroom.plugin_api import EVENT_MESSAGE_ENRICH, EnrichmentItem
from mindroom.plugin_testing import load_plugin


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


@pytest.mark.parametrize(
    ("first_latitude", "expected"),
    [pytest.param(0.000012, "Second", id="same-rounded-meter"), pytest.param(0.000008, "First", id="true-tie")],
)
def test_nearby_place_orders_by_unrounded_distance(first_latitude: float, expected: str) -> None:
    """Prefer the closer place even at equal display distance, but keep the first on a true tie."""
    places = [
        hooks.KnownPlace(name="First", latitude=first_latitude, longitude=0),
        hooks.KnownPlace(name="Second", latitude=-0.000008, longitude=0),
    ]

    match = hooks.find_nearby_place(0, 0, places)

    assert match is not None
    assert (match.place.name, match.distance_m) == (expected, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("point_fields", "status", "expected"),
    [
        pytest.param({"velocity": None}, 200, ("unknown", "unknown"), id="null-speed"),
        pytest.param(
            {"latitude": "0.125", "longitude": "-0.25", "speed": "20.0"}, 200, ("20.0", "driving"), id="numeric-string"
        ),
        pytest.param({"velocity": 0}, 200, ("0.0", "stationary"), id="zero-speed"),
        pytest.param({}, 200, ("0.0", "stationary"), id="omitted-speed"),
        pytest.param({"velocity": None, "latitude": "invalid"}, 200, None, id="invalid-coordinate"),
        pytest.param({"velocity": None, "latitude": 91.0}, 200, None, id="latitude-out-of-range"),
        pytest.param({"velocity": None, "longitude": -181.0}, 200, None, id="longitude-out-of-range"),
        pytest.param({}, 503, None, id="service-error"),
    ],
)
async def test_dispatch_location_enrichment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    point_fields: dict[str, object],
    status: int,
    expected: tuple[str, str] | None,
) -> None:
    """Dispatch the installed plugin against Dawarich responses served over loopback."""
    payload = json.dumps([{"latitude": 0.125, "longitude": -0.25, "timestamp": int(time.time()), **point_fields}])
    requests: list[str] = []

    class PointsHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - HTTP method handler name
            requests.append(self.path)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload.encode())

        def log_message(self, *_args: object, **_kwargs: object) -> None:
            pass

    fixture_key = f"fixture-{tmp_path.name}"
    monkeypatch.setenv("DAWARICH_API_KEY", fixture_key)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    (tmp_path / "places.yaml").write_text(
        "- {name: Fixture Place, latitude: 0.125, longitude: -0.25}\n", encoding="utf-8"
    )
    sender = "@tester:example.org"
    room = "!test:example.org"
    with capture_logs() as logs, ThreadingHTTPServer(("127.0.0.1", 0), PointsHandler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            with load_plugin(
                Path(__file__).resolve().parents[1],
                tmp_path,
                config={"agents": {"helper": {"display_name": "Helper", "access": {"users": [sender]}}}},
                settings={"dawarich_url": f"http://127.0.0.1:{server.server_port}", "places_path": "places.yaml"},
            ) as plugin:
                plugin.add_room(room, members={sender: "Tester"})
                results = [
                    await plugin.fire(
                        EVENT_MESSAGE_ENRICH,
                        agent="helper",
                        sender=sender,
                        room=room,
                        target_entity_name="helper",
                        target_member_names=None,
                    )
                    for _ in range(1 if expected is None else 2)
                ]
        finally:
            server.shutdown()
            thread.join()

    [request] = requests
    url = urlsplit(request)
    assert url.path == "/api/v1/points"
    assert parse_qs(url.query) == {"api_key": [fixture_key], "per_page": ["1"]}
    if status == 503:
        [warning] = [entry for entry in logs if entry["event"] == "Failed to fetch Dawarich location"]
        assert warning.get("error_type") == "HTTPStatusError"
        assert warning["log_level"] == "warning"
        assert warning["correlation_id"] == "$message1"
        assert fixture_key not in str(warning) and "http://" not in str(warning)
    if expected is None:
        assert results == [[]]
        return

    velocity, movement = expected
    for result in results:
        assert isinstance(result, list)
        [item] = result
        assert isinstance(item, EnrichmentItem)
        assert item.key == "location"
        assert item.persist is False
        assert item.minimal_required is True
        assert {
            "status: fresh",
            "latitude: 0.1250",
            "longitude: -0.2500",
            "nearby_place: Fixture Place",
            f"velocity_mps: {velocity}",
            f"movement_state: {movement}",
        } <= set(item.text.splitlines())
        assert ("suggestion:" in item.text) == (movement == "driving")


@pytest.mark.asyncio
async def test_hook_without_api_key_performs_no_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing credentials should make enrichment a clean no-op."""
    monkeypatch.delenv("DAWARICH_API_KEY", raising=False)
    ctx = SimpleNamespace()

    assert await hooks.location_enrich(ctx) == []


class _SlowAsyncClient:
    def __init__(self, **_kwargs: object) -> None:
        pass

    async def __aenter__(self) -> _SlowAsyncClient:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def get(self, *_args: object, **_kwargs: object) -> object:
        await asyncio.sleep(1.0)
        raise AssertionError("Slow request should have timed out")


@pytest.mark.asyncio
async def test_fetch_deadline_returns_stale_cached_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exceeding the fetch deadline should fall back to an expired cached fix."""
    stale_fix = hooks.LocationFix(latitude=37.7749, longitude=-122.4194, timestamp=1_700_000_000)
    cache_key = ("test-key", "http://dawarich.test")
    monkeypatch.setattr(
        hooks,
        "_LATEST_FIX_CACHE",
        {
            cache_key: hooks._LatestFixCacheEntry(
                fetched_at_monotonic=time.monotonic() - hooks.LATEST_FIX_CACHE_TTL_SECONDS - 1.0,
                fix=stale_fix,
            )
        },
    )
    monkeypatch.setattr(hooks, "FETCH_DEADLINE_SECONDS", 0.02)
    monkeypatch.setattr(hooks.httpx, "AsyncClient", _SlowAsyncClient)

    result = await hooks.fetch_latest_fix("test-key", dawarich_url="http://dawarich.test")

    assert result == stale_fix


@pytest.mark.asyncio
async def test_hook_returns_empty_when_fetch_misses_deadline_without_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a cached fix, exceeding the fetch deadline should log a warning and return []."""
    monkeypatch.setattr(hooks, "_LATEST_FIX_CACHE", {})
    monkeypatch.setenv("DAWARICH_API_KEY", "test-key")
    monkeypatch.setattr(hooks, "FETCH_DEADLINE_SECONDS", 0.02)
    monkeypatch.setattr(hooks.httpx, "AsyncClient", _SlowAsyncClient)
    logger = MagicMock()
    ctx = SimpleNamespace(settings={}, correlation_id="corr-1", logger=logger)

    assert await hooks.location_enrich(ctx) == []
    logger.warning.assert_called_once_with(
        "Failed to fetch Dawarich location", error_type="TimeoutError", correlation_id="corr-1"
    )
