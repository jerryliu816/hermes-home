"""The admin dashboard: who gets in, what it reports, and what it calls a problem."""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
import subprocess
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError

from hermes_home.api import dashboard as api
from hermes_home.api.app import create_app
from hermes_home.api.deps import AppState
from hermes_home.config import MeasurementConfig, SensorConfig, SensorsConfig
from hermes_home.core.errors import ConfigError
from hermes_home.core.ids import new_uid
from hermes_home.core.time import now_utc
from hermes_home.services import dashboard_service as svc
from hermes_home.storage.engine import create_verification_engine, session_scope
from hermes_home.storage.models import (
    CameraDeliveryGap,
    CameraHealth,
    CameraHealthInterval,
    Event,
    EventAnalysis,
    EventDelivery,
    SensorState,
    SensorSyncState,
)
from hermes_home.storage.repositories import DashboardRepository, DeliveryRepository
from hermes_home.vision.mock import MockVisionProvider

PASSWORD = "correct-horse-battery"
ROUTES = [
    "/dashboard",
    "/dashboard/app.js",
    "/dashboard/style.css",
    "/api/v1/dashboard/summary",
    "/api/v1/dashboard/history",
    "/api/v1/dashboard/events?camera=gecko",
]
GECKO = "image.gecko_event_image"


class Running:
    running = True


@pytest.fixture(autouse=True)
def quick_refusals(monkeypatch):
    monkeypatch.setattr(api, "FAILED_SIGN_IN_DELAY_SECONDS", 0)


@pytest.fixture
def state(session_factory, settings, home_config, cameras_config, fake_ha) -> AppState:
    settings.dashboard_password = PASSWORD
    return AppState(
        settings=settings,
        home=home_config,
        cameras=cameras_config,
        engine=create_verification_engine(settings.database_url),
        session_factory=session_factory,
        ha_client=fake_ha,
        vision=MockVisionProvider(),
        worker=Running(),
        health_monitor=Running(),
        reconciler=Running(),
        mcp_mounted=True,
    )


@pytest.fixture
async def client(state):
    app = create_app(state.settings)
    app.state.app_state = state
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


@pytest.fixture
def signed_in(client):
    client.auth = ("admin", PASSWORD)
    return client


async def add(session_factory, *rows) -> None:
    async with session_scope(session_factory) as session:
        session.add_all(rows)


def delivery(camera: str | None, disposition: str | None, at: datetime, **kw) -> EventDelivery:
    return EventDelivery(
        uid=new_uid(),
        received_at=at,
        source="home_assistant",
        delivery_key=new_uid(),
        correlation_id=new_uid(),
        next_attempt_at=at,
        disposition=disposition,
        raw_body={"camera": camera} if camera else None,
        **{"status": "completed" if disposition == "accepted" else "rejected", **kw},
    )


def event(entity: str, at: datetime, pictured: datetime | None = None) -> Event:
    return Event(
        uid=new_uid(),
        delivery_key=new_uid(),
        event_type="camera.motion",
        source="home_assistant",
        source_entity_id=entity,
        occurred_at=at,
        received_at=at,
        source_state_ts=pictured,
        payload={},
        created_at=at,
    )


def healthy(camera: str, at: datetime) -> list:
    return [
        CameraHealth(
            camera_key=camera,
            status="healthy",
            observed_status="healthy",
            checked_at=at,
            first_observed_at=at - timedelta(days=8),
        ),
        CameraHealthInterval(
            camera_key=camera,
            status="healthy",
            started_at=at - timedelta(days=8),
            observed_through=at,
        ),
    ]


async def summary(client) -> dict:
    response = await client.get("/api/v1/dashboard/summary")
    assert response.status_code == 200, response.text
    return response.json()


def titles(items) -> str:
    return " | ".join(i["title"] for i in items)


# --------------------------------------------------------------------------- #
# Sign-in
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("path", ROUTES)
async def test_every_route_needs_the_password(client, path) -> None:
    response = await client.get(path)
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Basic")

    response = await client.get(path, auth=("admin", PASSWORD))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "script-src 'self'" in response.headers["content-security-policy"]


@pytest.mark.parametrize("path", ROUTES)
async def test_without_a_password_the_dashboard_does_not_exist(client, state, path) -> None:
    state.settings.dashboard_password = ""
    for auth in (None, ("admin", ""), ("admin", PASSWORD)):
        assert (await client.get(path, auth=auth)).status_code == 404


@pytest.mark.parametrize(
    "header",
    [
        "Basic " + base64.b64encode(b"admin:wrong").decode(),
        "Basic " + base64.b64encode(f"root:{PASSWORD}".encode()).decode(),
        "Basic " + base64.b64encode(b"\xff\xfe").decode(),
        "Basic !!!",
        "Basic",
        f"Bearer {PASSWORD}",
    ],
)
async def test_bad_credentials_are_refused(client, header) -> None:
    response = await client.get("/dashboard", headers={"Authorization": header})
    assert response.status_code == 401


async def test_non_ascii_password_works(client, state) -> None:
    state.settings.dashboard_password = "contraseña-larga-ñ"
    given = base64.b64encode("admin:contraseña-larga-ñ".encode()).decode()
    response = await client.get("/dashboard", headers={"Authorization": f"Basic {given}"})
    assert response.status_code == 200


async def test_a_failed_attempt_is_logged_without_what_was_typed(client, monkeypatch) -> None:
    logged = []
    monkeypatch.setattr(api.logger, "warning", lambda *a, **k: logged.append((a, k)))
    await client.get("/dashboard", auth=("admin", "nearly-the-password"))
    assert len(logged) == 1
    assert "nearly-the-password" not in repr(logged)
    assert PASSWORD not in repr(logged)


def test_a_short_password_stops_startup_without_printing_it(settings) -> None:
    settings.dashboard_password = "short-pass1"  # 11
    with pytest.raises(ConfigError, match="DASHBOARD_PASSWORD") as caught:
        create_app(settings)
    assert "short-pass1" not in str(caught.value)
    settings.dashboard_password = "short-pass12"
    create_app(settings)


async def test_only_listed_files_are_served(signed_in) -> None:
    for name in ("index.html", "__init__.py", "..%2fconfig.py", "nope"):
        assert (await signed_in.get(f"/dashboard/{name}")).status_code == 404


def test_the_page_never_inserts_markup() -> None:
    script = (api.STATIC_DIR / "app.js").read_text()
    for risky in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert risky not in script


# --------------------------------------------------------------------------- #
# The summary
# --------------------------------------------------------------------------- #


async def test_an_empty_database_reports_unknowns_not_zeroes(signed_in) -> None:
    body = await summary(signed_in)
    data = body["data"]
    camera = next(c for c in data["cameras"] if c["key"] == "gecko")
    assert camera["status"] == "unknown"
    assert camera["uptime"] is None
    assert camera["picture_delay_seconds"] is None
    assert camera["last_event_at"] is None
    events = next(t for t in data["storage"]["types"] if t["key"] == "events")
    assert (events["rows"], events["oldest"]) == (0, None)
    assert data["storage"]["last_backup"] is None
    assert data["recent_events"] == []
    assert data["readings"] == []
    assert body["verdict"] == "attention"


async def test_a_healthy_camera_that_stores_nothing_is_a_problem(
    signed_in, session_factory
) -> None:
    now = now_utc()
    last = now - timedelta(days=10)
    await add(
        session_factory,
        *healthy("gecko", now),
        event(GECKO, last, last + timedelta(seconds=60)),
        *[
            delivery("gecko", "rejected_stale_image", now - timedelta(days=2, hours=i))
            for i in range(6)
        ],
    )
    body = await summary(signed_in)
    camera = next(c for c in body["data"]["cameras"] if c["key"] == "gecko")
    assert camera["status"] == "healthy"
    assert camera["recording_fault"] == "week"
    assert (camera["stored"], camera["triggers"]) == (0, 6)
    assert camera["uptime"] == 1.0
    item = next(i for i in body["attention"] if "storing almost nothing" in i["title"])
    assert "Gecko stored 0 of 6" in item["detail"]
    assert item["since"] == last.isoformat()


async def test_a_recovering_camera_is_shown_but_raises_no_warning(
    signed_in, session_factory
) -> None:
    now = now_utc()
    await add(
        session_factory,
        *healthy("gecko", now),
        *[
            delivery("gecko", "rejected_stale_image", now - timedelta(days=3, minutes=i))
            for i in range(40)
        ],
        *[delivery("gecko", "accepted", now - timedelta(hours=1, minutes=i)) for i in range(6)],
        # Still being worked on: neither stored nor lost.
        *[delivery("gecko", None, now - timedelta(minutes=i)) for i in range(5)],
    )
    body = await summary(signed_in)
    camera = next(c for c in body["data"]["cameras"] if c["key"] == "gecko")
    assert (camera["stored"], camera["triggers"]) == (6, 46)
    assert camera["recording_fault"] == "recovering"
    assert not any("storing almost nothing" in i["title"] for i in body["attention"])


async def test_a_busy_camera_does_not_crowd_the_others_out(signed_in, session_factory) -> None:
    now = now_utc()
    await add(
        session_factory,
        *[event(GECKO, now - timedelta(minutes=i)) for i in range(30)],
        *[event("image.driveway_event_image", now - timedelta(days=1, hours=i)) for i in range(2)],
        *[event("image.other", now - timedelta(days=2, hours=i)) for i in range(9)],
    )
    recent = (await summary(signed_in))["data"]["recent_events"]
    times = [datetime.fromisoformat(e["occurred_at"]) for e in recent]
    assert times == sorted(times, reverse=True)
    assert len(recent) == 10
    day = timedelta(days=1)
    # 3 + 2 + 3 leaves room for 2, which go to the newest events left over.
    assert sum(now - t < day for t in times) == 5
    assert sum(day <= now - t < 2 * day for t in times) == 2
    assert sum(now - t >= 2 * day for t in times) == 3


async def test_a_lone_camera_fills_the_list(signed_in, session_factory) -> None:
    now = now_utc()
    await add(session_factory, *[event(GECKO, now - timedelta(minutes=i)) for i in range(12)])
    assert len((await summary(signed_in))["data"]["recent_events"]) == 10


async def test_one_cameras_events_can_be_asked_for(signed_in, session_factory) -> None:
    now = now_utc()
    await add(
        session_factory,
        *[event(GECKO, now - timedelta(hours=1, minutes=i)) for i in range(12)],
        event("image.other", now),
    )
    url = "/api/v1/dashboard/events"
    body = (await signed_in.get(url, params={"camera": "gecko"})).json()
    assert [e["camera"] for e in body["events"]] == ["Gecko"] * 10
    assert (await signed_in.get(url, params={"camera": "nope"})).status_code == 404
    assert (await signed_in.get(url)).status_code == 422


async def test_picture_delay_ignores_events_with_no_picture_time(
    signed_in, session_factory
) -> None:
    now = now_utc()
    await add(
        session_factory,
        event(GECKO, now - timedelta(hours=3), now - timedelta(hours=3) + timedelta(seconds=4)),
        event(GECKO, now - timedelta(hours=2), now - timedelta(hours=2) + timedelta(seconds=8)),
        event(GECKO, now - timedelta(hours=1)),
    )
    body = await summary(signed_in)
    camera = next(c for c in body["data"]["cameras"] if c["key"] == "gecko")
    assert camera["picture_delay_seconds"] == 6.0
    assert camera["pictures_unconfirmed"] == 1


async def test_cleared_bodies_name_no_camera_but_stay_in_history(
    signed_in, session_factory
) -> None:
    """A pruned body is JSON null, not SQL NULL."""
    now = now_utc()
    await add(session_factory, delivery("gecko", "accepted", now - timedelta(days=5)))
    async with session_scope(session_factory) as session:
        assert await DeliveryRepository(session).prune_raw_bodies(older_than_days=1) == 1
        rows = await DashboardRepository(session).camera_outcomes(since=now - timedelta(days=7))
        assert rows == []
    history = (await signed_in.get("/api/v1/dashboard/history?range=7d")).json()
    assert sum(c["stored"] for c in history["columns"]) == 1


async def test_sizes_are_measured_once_and_reused(signed_in, state, monkeypatch) -> None:
    calls = []
    real = DashboardRepository.table_bytes

    async def counted(self):
        calls.append(1)
        return await real(self)

    monkeypatch.setattr(DashboardRepository, "table_bytes", counted)
    first = await summary(signed_in)
    await summary(signed_in)
    assert len(calls) == 1
    sizes = {t["key"]: t["bytes"] for t in first["data"]["storage"]["types"]}
    assert sizes["events"] > 0
    measured, value = state.storage_sizes
    state.storage_sizes = (measured - svc.SIZES_MAX_AGE - timedelta(seconds=1), value)
    await summary(signed_in)
    assert len(calls) == 2


async def test_a_sqlite_without_dbstat_reports_size_unknown(
    signed_in, session_factory, monkeypatch
) -> None:
    async with session_scope(session_factory) as session:
        real = session.execute

        async def refuse(*args, **kwargs):
            if "dbstat" in str(args[0]):
                raise OperationalError("x", {}, Exception("no such table: dbstat"))
            return await real(*args, **kwargs)

        monkeypatch.setattr(session, "execute", refuse)
        assert await DashboardRepository(session).table_bytes() is None

    async def none(self):
        return None

    monkeypatch.setattr(DashboardRepository, "table_bytes", none)
    storage = (await summary(signed_in))["data"]["storage"]
    assert storage["growth_bytes_per_day"] is None
    assert all(t["bytes"] is None for t in storage["types"])


async def test_an_unreadable_database_is_critical_not_a_crash(signed_in, state) -> None:
    def broken():
        raise RuntimeError("disk gone")

    state.session_factory = broken
    body = await summary(signed_in)
    assert body["verdict"] == "critical"
    assert body["data"] is None
    assert "database cannot be read" in titles(body["attention"])


async def test_readings_out_of_range_say_when_that_began(signed_in, state, session_factory) -> None:
    now = now_utc().replace(microsecond=0)
    state.sensors = SensorsConfig(
        sensors={
            "tank": SensorConfig(
                name="Tank",
                location="gecko_enclosure",
                measurements={
                    "temperature": MeasurementConfig(
                        entity="sensor.t", unit="°F", range={"min": 72, "max": 90}
                    )
                },
            )
        }
    )
    began = now - timedelta(hours=3)

    def step(hours: float, value: float) -> SensorState:
        return SensorState(
            sensor_key="tank",
            measurement="temperature",
            started_at=now - timedelta(hours=hours),
            value=value,
            status="ok",
            unit="°F",
        )

    await add(
        session_factory,
        SensorSyncState(
            sensor_key="tank",
            measurement="temperature",
            entity_id="sensor.t",
            synced_through=now,
            first_synced_at=now - timedelta(days=2),
            unit="°F",
        ),
        step(30, 75),
        step(3, 70),
        step(1, 69),  # still out: the reading moved, the excursion did not restart
    )
    body = await summary(signed_in)
    [sensor] = body["data"]["readings"]
    assert sensor["measurements"][0]["in_range"] is False
    item = next(i for i in body["attention"] if "out of range" in i["title"])
    assert item["title"] == "Tank: temperature out of range"
    assert "Now 69°F; expected between 72 and 90°F" in item["detail"]
    assert datetime.fromisoformat(item["since"]) == began


# --------------------------------------------------------------------------- #
# Rules, on each side of their thresholds
# --------------------------------------------------------------------------- #


def tally(triggers: int, stored: int = 0, stale: int = 0) -> Counter:
    return Counter(triggers=triggers, stored=stored, stale=stale)


@pytest.mark.parametrize(
    ("week", "day", "expected"),
    [
        (tally(5), tally(0), "week"),
        (tally(4), tally(0), None),
        (tally(100, stored=19), tally(0), "week"),
        (tally(100, stored=20), tally(0), None),
        (tally(100, stored=90), tally(4, stored=2, stale=2), "day"),
        (tally(100, stored=90), tally(5, stored=3, stale=2), None),
        (tally(100, stored=90), tally(2, stale=2), None),
        (tally(0), tally(0), None),
    ],
)
def test_camera_fault_thresholds(week, day, expected) -> None:
    assert svc.camera_fault(week, day, tally(10)) == expected


@pytest.mark.parametrize(
    ("week", "day", "latest", "expected"),
    [
        (tally(100, stored=6), tally(6, stored=6), tally(10, stored=6), "recovering"),
        (tally(100, stored=5), tally(5, stored=5), tally(10, stored=5), "week"),
        # Quiet since it recovered: nothing new, so nothing changes.
        (tally(100, stored=6), tally(0), tally(10, stored=6), "recovering"),
        # Good recent run, but half of today was still lost.
        (tally(100, stored=8), tally(16, stored=8, stale=8), tally(10, stored=8), "week"),
        # Too few triggers to have shown a recovery.
        (tally(15, stored=2), tally(1, stored=1), tally(10, stored=1), "week"),
        # Recovering is only about a bad week.
        (tally(100, stored=90), tally(0), tally(10, stored=10), None),
        (tally(100, stored=90), tally(4, stored=2, stale=2), tally(10, stored=8), "day"),
    ],
)
def test_a_camera_recovers_when_its_latest_triggers_are_stored(week, day, latest, expected) -> None:
    assert svc.camera_fault(week, day, latest) == expected


def test_duplicates_are_not_losses_and_unfinished_triggers_do_not_count() -> None:
    out = svc._tally([("a", "duplicate_content", 3), ("a", None, 9), ("a", "accepted", 1)])
    assert out["a"] == Counter(triggers=4, stored=4)


def camera(**kw) -> dict:
    base = {
        "name": "Porch",
        "status": "healthy",
        "reason": None,
        "offline_since": None,
        "checked_at": None,
        "recording_fault": None,
        "last_event_at": None,
        "window_days": 7,
        "triggers": 0,
        "stored": 0,
        "day_triggers": 0,
        "day_stale": 0,
    }
    return base | kw


@pytest.mark.parametrize("status", ["offline", "degraded", "unknown"])
def test_a_camera_that_is_not_healthy_is_raised(status) -> None:
    assert svc.camera_items([camera()]) == []
    [item] = svc.camera_items([camera(status=status), camera()])
    assert item["title"].startswith("1 camera ")


def storage(free: int = 500, backup: datetime | None = None) -> dict:
    return {
        "disk_total_bytes": 1000,
        "disk_free_bytes": free,
        "last_backup": {"at": backup.isoformat(), "bytes": 1} if backup else None,
    }


def test_disk_and_backup_thresholds() -> None:
    now = datetime(2026, 12, 29, tzinfo=UTC)
    fresh = now - timedelta(days=14)
    assert svc.storage_items(storage(50, fresh), now) == []
    [disk] = svc.storage_items(storage(49, fresh), now)
    assert disk["severity"] == "critical"
    [old] = svc.storage_items(storage(500, fresh - timedelta(seconds=1)), now)
    assert "14 days" in old["title"]
    [missing] = svc.storage_items(storage(500, None), now)
    assert "unknown" in missing["title"]


def reading(**kw) -> dict:
    base = {
        "sensor": "Tank",
        "measurement": "temperature",
        "status": "ok",
        "value": 80.0,
        "unit": "°F",
        "in_range": True,
        "limits_now": {"min": 72, "max": 90},
        "value_since": "2026-12-29T10:00:00-08:00",
        "confirmed_through": "2026-12-29T10:00:00-08:00",
        "out_since": None,
    }
    return base | kw


def test_reading_rules() -> None:
    assert svc.reading_items([reading(), reading(in_range=None)]) == []
    [stale] = svc.reading_items([reading(status="stale"), reading(status="never_synced")])
    assert stale["title"] == "2 sensor readings out of date"
    [gone] = svc.reading_items([reading(status="unavailable", value=None, in_range=None)])
    assert gone["title"] == "1 sensor reading unavailable"
    [low] = svc.reading_items(
        [reading(in_range=False, value=15.0, unit="%", limits_now={"min": 20, "max": None})]
    )
    assert low["detail"] == "Now 15%; expected at least 20%."


async def test_pipeline_rules(signed_in, session_factory) -> None:
    now = now_utc()
    before = titles((await summary(signed_in))["attention"])
    for phrase in ("never arrived", "waiting", "could not be processed", "without a description"):
        assert phrase not in before

    def gap(at: datetime) -> CameraDeliveryGap:
        return CameraDeliveryGap(
            camera_key="gecko",
            trigger_entity="x",
            ha_trigger_at=at,
            detected_at=at,
            status="missing",
            reason="webhook_not_received",
        )

    def analysis(attempt: int, status: str) -> EventAnalysis:
        return EventAnalysis(
            event_id=1,
            attempt=attempt,
            status=status,
            provider="mock",
            prompt_version="1",
            started_at=now - timedelta(hours=1),
        )

    await add(session_factory, event(GECKO, now - timedelta(hours=1)))
    await add(
        session_factory,
        # Just outside each window: none of these may be raised.
        gap(now - timedelta(hours=25)),
        delivery("gecko", None, now - timedelta(hours=25), status="failed"),
        delivery("gecko", None, now - timedelta(minutes=9), status="pending"),
        analysis(1, "failed"),
        analysis(2, "ok"),
    )
    assert titles((await summary(signed_in))["attention"]) == before

    await add(
        session_factory,
        gap(now - timedelta(hours=23)),
        delivery("gecko", None, now - timedelta(hours=23), status="failed"),
        delivery("gecko", None, now - timedelta(minutes=11), status="processing"),
        event(GECKO, now - timedelta(minutes=30)),
    )
    failed = analysis(1, "failed")
    failed.event_id = 2
    await add(session_factory, failed)
    after = titles((await summary(signed_in))["attention"])
    assert "1 trigger never arrived" in after
    assert "1 event could not be processed" in after
    assert "waiting to be processed" in after
    assert "1 event stored without a description" in after


async def test_a_failing_check_is_critical_and_listed_first(signed_in, state) -> None:
    state.worker = None
    state.integrity_ok, state.integrity_detail = False, "row 7 missing from index"
    body = await summary(signed_in)
    assert body["verdict"] == "critical"
    first = body["attention"][:2]
    assert {i["severity"] for i in first} == {"critical"}
    assert "integrity" in titles(first)
    assert "worker" in titles(first)
    assert "row 7 missing from index" in [i["detail"] for i in first]


async def test_ready_keeps_its_shape(client, state) -> None:
    response = await client.get("/ready")
    body = response.json()
    assert (response.status_code, body["ready"]) == (200, True)
    assert set(body) == {"ready", "time", "checks"}
    assert list(body["checks"]) == [
        "database",
        "integrity",
        "migrations",
        "worker",
        "camera_health",
        "delivery_reconciliation",
        "mcp",
        "config",
    ]
    state.worker = None
    response = await client.get("/ready")
    assert (response.status_code, response.json()["ready"]) == (503, False)


# --------------------------------------------------------------------------- #
# History
# --------------------------------------------------------------------------- #


async def _history(session_factory, settings, monkeypatch, now, span, *times):
    monkeypatch.setattr(svc, "now_utc", lambda: now)
    settings.display_timezone = "America/Los_Angeles"
    await add(session_factory, *[delivery("gecko", "accepted", t) for t in times])
    async with session_scope(session_factory) as session:
        return await svc.build_history(session, settings, span)


async def test_days_are_local_not_utc(session_factory, settings, monkeypatch) -> None:
    now = datetime(2026, 12, 30, 3, 0, tzinfo=UTC)  # 7pm on the 29th in Los Angeles
    history = await _history(
        session_factory,
        settings,
        monkeypatch,
        now,
        "7d",
        datetime(2026, 12, 29, 7, 59, 59, tzinfo=UTC),  # 11:59:59pm on the 28th
        datetime(2026, 12, 29, 8, 0, tzinfo=UTC),  # midnight, the 29th
        datetime(2026, 12, 23, 7, 59, tzinfo=UTC),  # before the window
    )
    days = {c["date"]: c["stored"] for c in history["columns"]}
    assert len(days) == 7
    assert next(iter(days)) == "2026-12-23"
    assert (days["2026-12-28"], days["2026-12-29"]) == (1, 1)
    assert sum(days.values()) == 2


async def test_days_survive_a_clock_change(session_factory, settings, monkeypatch) -> None:
    # Clocks go back on 2026-11-01, so that day is 25 hours long.
    history = await _history(
        session_factory,
        settings,
        monkeypatch,
        datetime(2026, 11, 3, 20, 0, tzinfo=UTC),
        "7d",
        datetime(2026, 11, 1, 7, 0, tzinfo=UTC),  # midnight PDT
        datetime(2026, 11, 2, 7, 59, tzinfo=UTC),  # 11:59pm PST, same day
        datetime(2026, 11, 2, 8, 0, tzinfo=UTC),  # midnight PST
    )
    days = {c["date"]: c["stored"] for c in history["columns"]}
    assert len(days) == 7
    assert (days["2026-11-01"], days["2026-11-02"]) == (2, 1)


async def test_long_history_is_drawn_by_week(session_factory, settings, monkeypatch) -> None:
    now = datetime(2026, 12, 30, 20, 0, tzinfo=UTC)
    history = await _history(
        session_factory, settings, monkeypatch, now, "all", now - timedelta(days=200), now
    )
    assert history["period"] == "week"
    assert len(history["columns"]) in (29, 30)
    assert (history["columns"][0]["stored"], history["columns"][-1]["stored"]) == (1, 1)


async def test_history_with_nothing_stored(signed_in) -> None:
    for span in ("7d", "30d", "all"):
        body = (await signed_in.get(f"/api/v1/dashboard/history?range={span}")).json()
        assert sum(c["stored"] for c in body["columns"]) == 0
        assert body["events_by_type"] == {}
    assert (await signed_in.get("/api/v1/dashboard/history?range=1y")).status_code == 422


# --------------------------------------------------------------------------- #
# The backup marker
# --------------------------------------------------------------------------- #


def test_marker_is_read_or_honestly_unknown(tmp_path) -> None:
    db = tmp_path / "hermes-home.db"
    marker = tmp_path / svc.BACKUP_MARKER
    assert svc.read_backup_marker(None) is None
    assert svc.read_backup_marker(db) is None
    for bad in ("", "[]", "{}", '{"finished_at": "yesterday", "bytes": 1}'):
        marker.write_text(bad)
        assert svc.read_backup_marker(db) is None
    marker.write_text('{"finished_at": "2026-12-29T18:18:34Z", "bytes": 42}')
    assert svc.read_backup_marker(db) == {
        "at": datetime(2026, 12, 29, 18, 18, 34, tzinfo=UTC),
        "bytes": 42,
    }


async def test_backup_script_leaves_a_marker_the_dashboard_can_read(
    engine, settings, tmp_path
) -> None:
    await engine.dispose()
    db = svc.database_path(settings)
    # Run from a copy: the script backs up the .env of the tree it sits in, and
    # a test must never copy a developer's real secrets anywhere.
    script = tmp_path / "tree" / "scripts" / "backup.sh"
    script.parent.mkdir(parents=True)
    shutil.copy(api.STATIC_DIR.parents[2] / "scripts" / "backup.sh", script)
    await asyncio.to_thread(
        subprocess.run,
        ["bash", str(script), str(tmp_path / "backups")],
        check=True,
        capture_output=True,
        env={
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin",
            "HOME": str(tmp_path),
            "DB": str(db),
            # No such container, so the script copies this test's own database.
            "CONTAINER": "hermes-home-no-such-container",
        },
    )
    marker = svc.read_backup_marker(db)
    assert marker is not None
    [backup] = (tmp_path / "backups").glob("*/hermes-home.db")
    assert marker["bytes"] == backup.stat().st_size
    assert abs(now_utc() - marker["at"]) < timedelta(minutes=1)
    assert set(json.loads((db.parent / svc.BACKUP_MARKER).read_text())) == {"finished_at", "bytes"}
