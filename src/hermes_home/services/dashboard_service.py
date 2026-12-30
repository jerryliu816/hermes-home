"""What the admin dashboard shows: the state of everything stored here.

Two rules shape it. Problems are *derived*, never stored, so the page cannot
show one that has since cleared. And a figure that could not be determined is
None, never 0: the page prints "unknown", because a dashboard that turns
missing data into a reassuring number is worse than none.

All timestamps leave here as UTC ISO strings or with their offset; the page
renders them in the display timezone.
"""

from __future__ import annotations

import json
import shutil
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import datetime, time, timedelta
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from hermes_home.config import Settings
from hermes_home.core.time import ensure_utc, now_utc, parse_ha_timestamp
from hermes_home.domain.dto import CameraHealthView, EventBrief
from hermes_home.health.coverage import get_camera_coverage, meaning_of
from hermes_home.services.energy_service import period_edges
from hermes_home.services.event_service import EventService
from hermes_home.services.sensor_service import SensorService
from hermes_home.storage.engine import session_scope
from hermes_home.storage.models import (
    CameraDeliveryGap,
    CameraHealthInterval,
    Disposition,
    Event,
    EventAnalysis,
    EventDelivery,
    HealthStatus,
    Incident,
    SensorState,
    SensorStatus,
    ThermostatChange,
    Zone,
)
from hermes_home.storage.repositories import (
    CameraHealthRepository,
    DashboardRepository,
    DeliveryGapRepository,
    DeliveryRepository,
)

if TYPE_CHECKING:
    from hermes_home.api.deps import AppState

# --------------------------------------------------------------------------- #
# When something needs attention
# --------------------------------------------------------------------------- #

CRITICAL = "critical"
WARNING = "warning"

DISK_FREE_MIN_FRACTION = 0.05

#: Over a week: enough triggers to judge, and hardly any of them stored.
CAMERA_WEEK_MIN_TRIGGERS = 5
CAMERA_WEEK_MIN_STORED_FRACTION = 0.20
#: Over a day: a fault too recent for the week's figures to show.
CAMERA_DAY_MIN_TRIGGERS = 3
CAMERA_DAY_MAX_STALE_FRACTION = 0.50
#: After a bad week: more than half of this many latest triggers stored. Counted
#: in triggers, not hours, so a camera that goes quiet does not change state.
CAMERA_RECOVERY_TRIGGERS = 10
CAMERA_RECOVERY_MIN_STORED_FRACTION = 0.50

QUEUE_MAX_AGE = timedelta(minutes=10)
BACKUP_MAX_AGE = timedelta(days=14)

RECENT_WINDOW = timedelta(hours=24)
WEEK = timedelta(days=7)

# --------------------------------------------------------------------------- #

SIZES_MAX_AGE = timedelta(minutes=5)
SPARKLINE_BUCKETS = 48
RECENT_EVENTS = 10
#: Of those, how many one source may take while others have events to show.
RECENT_PER_SOURCE = 3
TOP_TAGS = 8
#: Beyond this many days, history is drawn by week: columns stay readable.
MAX_DAILY_COLUMNS = 92

BACKUP_MARKER = "last-backup.json"


def _iso(value: datetime | None) -> str | None:
    return ensure_utc(value).isoformat() if value is not None else None


def _item(
    severity: str,
    title: str,
    detail: str,
    *,
    since: datetime | str | None = None,
    command: str | None = None,
    doc: str | None = None,
) -> dict[str, Any]:
    return {
        "severity": severity,
        "title": title,
        "detail": detail,
        "since": _iso(since) if isinstance(since, datetime) else since,
        "command": command,
        "doc": doc,
    }


def _count(n: int, noun: str) -> str:
    return f"{n:,} {noun}{'' if n == 1 else 's'}"


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #

#: (key, label, tables, model, its time column, retention wording). The first
#: table is the one whose rows are counted; the rest are its satellites.
MEMORY_TYPES: list[tuple[str, str, tuple[str, ...], Any, Any, Callable[[Settings], str]]] = [
    (
        "events",
        "Events",
        ("events", "event_tags"),
        Event,
        Event.occurred_at,
        lambda s: "Kept indefinitely",
    ),
    (
        "descriptions",
        "Scene descriptions",
        ("event_analyses",),
        EventAnalysis,
        EventAnalysis.started_at,
        lambda s: "Kept indefinitely",
    ),
    (
        "incidents",
        "Incidents",
        ("incidents",),
        Incident,
        Incident.started_at,
        lambda s: "Kept indefinitely",
    ),
    (
        "readings",
        "Sensor readings",
        ("sensor_states", "sensor_sync_state"),
        SensorState,
        SensorState.started_at,
        lambda s: f"{s.sensor_retention_days} days",
    ),
    (
        "deliveries",
        "Delivery log",
        ("event_deliveries",),
        EventDelivery,
        EventDelivery.received_at,
        lambda s: f"Kept; raw content cleared after {s.delivery_raw_retention_days} days",
    ),
    (
        "camera_health",
        "Camera health history",
        ("camera_health_intervals", "camera_health"),
        CameraHealthInterval,
        CameraHealthInterval.started_at,
        lambda s: "Kept indefinitely",
    ),
    (
        "delivery_gaps",
        "Missed deliveries",
        ("camera_delivery_gaps", "camera_pipeline_state"),
        CameraDeliveryGap,
        CameraDeliveryGap.ha_trigger_at,
        lambda s: "Kept indefinitely",
    ),
    (
        "thermostat",
        "Thermostat changes",
        ("thermostat_changes",),
        ThermostatChange,
        ThermostatChange.requested_at,
        lambda s: "Kept indefinitely",
    ),
    (
        "home_map",
        "Home map",
        ("zones", "zone_edges", "entity_zones"),
        Zone,
        None,
        lambda s: "Rebuilt from config at startup",
    ),
]


def database_path(settings: Settings) -> Path | None:
    name = make_url(settings.database_url).database
    return Path(name) if name and name != ":memory:" else None


def read_backup_marker(path: Path | None) -> dict[str, Any] | None:
    """When ``make backup`` last succeeded, from the note it leaves beside the database.

    The backups themselves are on the host, out of this container's sight.
    """
    if path is None:
        return None
    try:
        raw = json.loads((path.parent / BACKUP_MARKER).read_text())
        return {"at": parse_ha_timestamp(raw["finished_at"]), "bytes": int(raw["bytes"])}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def file_sizes(path: Path | None) -> tuple[int | None, int | None, int | None, int | None]:
    """(database, write-ahead log, disk total, disk free) in bytes; None if unknown."""
    if path is None:
        return None, None, None, None
    try:
        total = path.stat().st_size
        usage = shutil.disk_usage(path.parent)
    except OSError:
        return None, None, None, None
    try:
        wal = Path(f"{path}-wal").stat().st_size
    except OSError:
        wal = 0  # no log file: everything is in the database itself
    return total, wal, usage.total, usage.free


async def _table_bytes(
    state: AppState, repo: DashboardRepository, now: datetime
) -> dict[str, int] | None:
    cached = state.storage_sizes
    if cached is None or now - cached[0] > SIZES_MAX_AGE:
        cached = state.storage_sizes = (now, await repo.table_bytes())
    return cached[1]


async def _storage(state: AppState, repo: DashboardRepository, now: datetime) -> dict[str, Any]:
    settings = state.settings
    sizes = await _table_bytes(state, repo, now)
    types: list[dict[str, Any]] = []
    growth = 0.0
    for key, label, tables, model, moment, kept in MEMORY_TYPES:
        stats = await repo.table_stats(model, moment, since=now - WEEK)
        size = sum(sizes.get(t, 0) for t in tables) if sizes is not None else None
        if size and stats["rows"] and stats["recent"]:
            # A database younger than a week has had less than a week to grow.
            days = min(7.0, max((now - stats["oldest"]).total_seconds() / 86400, 1.0))
            growth += size / stats["rows"] * stats["recent"] / days
        types.append(
            {
                "key": key,
                "label": label,
                "bytes": size,
                "rows": stats["rows"],
                "oldest": _iso(stats["oldest"]),
                "newest": _iso(stats["newest"]),
                "added_7d": stats["recent"],
                "kept": kept(settings),
            }
        )

    path = database_path(settings)
    total, wal, disk_total, disk_free = file_sizes(path)
    backup = read_backup_marker(path)
    return {
        "database_bytes": total,
        "wal_bytes": wal,
        "growth_bytes_per_day": round(growth) if sizes is not None else None,
        "disk_total_bytes": disk_total,
        "disk_free_bytes": disk_free,
        "types": types,
        "last_backup": {"at": _iso(backup["at"]), "bytes": backup["bytes"]} if backup else None,
    }


# --------------------------------------------------------------------------- #
# Cameras
# --------------------------------------------------------------------------- #


def _tally(rows: list[tuple[str, str | None, int]]) -> dict[str, Counter[str]]:
    """Per camera: triggers, stored, stale. A trigger still being worked on is not one yet."""
    out: dict[str, Counter[str]] = defaultdict(Counter)
    for camera, disposition, n in rows:
        if disposition is None:
            continue
        out[camera]["triggers"] += n
        if disposition == Disposition.REJECTED_STALE_IMAGE:
            out[camera]["stale"] += n
        elif disposition in (Disposition.ACCEPTED, Disposition.DUPLICATE_CONTENT):
            # A duplicate's event is stored already; nothing was lost.
            out[camera]["stored"] += n
    return out


def camera_fault(week: Counter[str], day: Counter[str], latest: Counter[str]) -> str | None:
    """Is this camera triggering without being recorded?

    'week' or 'day' while it is, 'recovering' when only the older part of the
    week was bad, None when all is well.
    """
    failing_today = (
        day["triggers"] >= CAMERA_DAY_MIN_TRIGGERS
        and day["stale"] >= CAMERA_DAY_MAX_STALE_FRACTION * day["triggers"]
    )
    if (
        week["triggers"] >= CAMERA_WEEK_MIN_TRIGGERS
        and week["stored"] < CAMERA_WEEK_MIN_STORED_FRACTION * week["triggers"]
    ):
        recovered = latest["stored"] > CAMERA_RECOVERY_MIN_STORED_FRACTION * latest["triggers"]
        return "recovering" if recovered and not failing_today else "week"
    return "day" if failing_today else None


async def _cameras(
    session: AsyncSession,
    state: AppState,
    repo: DashboardRepository,
    health: list[CameraHealthView],
    now: datetime,
) -> list[dict[str, Any]]:
    settings = state.settings
    # The camera's name lives only in the raw body, so a short retention also
    # shortens how far back these can look.
    window = min(WEEK, timedelta(days=settings.delivery_raw_retention_days))
    week = _tally(await repo.camera_outcomes(since=now - window))
    day = _tally(await repo.camera_outcomes(since=now - RECENT_WINDOW))
    latest = _tally(
        await repo.latest_camera_outcomes(since=now - window, limit=CAMERA_RECOVERY_TRIGGERS)
    )
    confirmed = await repo.last_confirmed_images()
    delays: dict[str | None, list[float]] = defaultdict(list)
    unconfirmed: Counter[str | None] = Counter()
    for entity, occurred, pictured in await repo.image_times(since=now - window):
        if pictured is None:
            unconfirmed[entity] += 1
        else:
            delays[entity].append((pictured - occurred).total_seconds())

    out = []
    for view in health:
        cfg = state.cameras.cameras[view.key]
        # Events are recorded against the event-image entity when there is one.
        entity = cfg.event_image_entity or cfg.camera_entity
        coverage = await get_camera_coverage(
            CameraHealthRepository(session),
            view.key,
            start=now - WEEK,
            end=now,
            grace_seconds=settings.camera_health_gap_tolerance_seconds,
        )
        down = sum((g.end - g.start).total_seconds() for g in coverage.gaps)
        unseen = sum((u.end - u.start).total_seconds() for u in coverage.unknown_periods)
        watched = WEEK.total_seconds() - unseen
        fault = camera_fault(week[view.key], day[view.key], latest[view.key])
        out.append(
            {
                "key": view.key,
                "name": view.name,
                "status": view.status,
                "reason": meaning_of(view.reason) or view.reason,
                "offline_since": _iso(view.offline_since),
                "checked_at": _iso(view.checked_at),
                "recording_fault": fault,
                "last_event_at": _iso(view.last_event_at),
                "window_days": window.days,
                "triggers": week[view.key]["triggers"],
                "stored": week[view.key]["stored"],
                "stale": week[view.key]["stale"],
                "day_triggers": day[view.key]["triggers"],
                "day_stale": day[view.key]["stale"],
                "last_picture_at": _iso(confirmed.get(entity)) if entity else None,
                "picture_delay_seconds": (
                    round(median(delays[entity]), 1) if delays[entity] else None
                ),
                "pictures_unconfirmed": unconfirmed[entity],
                "uptime": round((watched - down) / watched, 4) if watched > 1 else None,
                "uptime_known": round(watched / WEEK.total_seconds(), 4),
            }
        )
    return out


# --------------------------------------------------------------------------- #
# Readings
# --------------------------------------------------------------------------- #


def out_of_range_since(series: dict[str, Any]) -> str | None:
    """When the current excursion began, from a measurement's last 24 hours.

    Not ``value_since``: that is when the reading last moved, and it moves
    all through an excursion. None when the list of spans was cut short.
    """
    out = series.get("out_of_range")
    if not out or not out["spans"] or out.get("spans_omitted"):
        return None
    return out["spans"][-1]["start"]


async def _readings(
    session: AsyncSession, state: AppState, now: datetime
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(sensors as displayed, every measurement's current state for the rules)."""
    service = SensorService(session, settings=state.settings, sensors=state.sensors)
    current = await service.current(sorted(state.sensors.sensors))
    shown: list[dict[str, Any]] = []
    everything: list[dict[str, Any]] = []
    for sensor in current:
        cfg = state.sensors.sensors[sensor["key"]]
        measurements = []
        energy = cfg.energy
        # An energy system has a dozen meters; show the few that say how it is.
        wanted = (
            [
                n
                for n in (energy.battery_level, *energy.power.values(), energy.grid_connected)
                if n is not None
            ]
            if energy is not None
            else list(sensor["measurements"])
        )
        history = {}
        for name, reading in sensor["measurements"].items():
            since = None
            if name in wanted or reading["in_range"] is False:
                [history[name]] = await service.history(
                    [sensor["key"]],
                    name,
                    start=now - RECENT_WINDOW,
                    end=now,
                    max_buckets=SPARKLINE_BUCKETS,
                )
            if reading["in_range"] is False:
                since = out_of_range_since(history[name])
            everything.append(
                {
                    "sensor": sensor["name"],
                    "measurement": name.replace("_", " "),
                    "out_since": since,
                    **reading,
                }
            )
        for name in wanted:
            reading = sensor["measurements"].get(name)
            if reading is None or cfg.measurements[name].total:
                continue
            series = history[name]
            measurements.append(
                {
                    "name": name.replace("_", " "),
                    "on_off": cfg.measurements[name].states is not None,
                    **{
                        k: reading[k]
                        for k in (
                            "value",
                            "unit",
                            "status",
                            "value_since",
                            "confirmed_through",
                            "limits_now",
                            "in_range",
                        )
                    },
                    "trend": [b["mean"] for b in series["trend"]["buckets"]],
                    "low": series["summary"]["min"],
                    "high": series["summary"]["max"],
                }
            )
        shown.append(
            {
                "key": sensor["key"],
                "name": sensor["name"],
                "kind": sensor["kind"],
                "measurements": measurements,
            }
        )
    return shown, everything


# --------------------------------------------------------------------------- #
# Rules
# --------------------------------------------------------------------------- #

CHECK_TITLES = {
    "database": "The database cannot be read",
    "integrity": "The database failed its integrity check",
    "migrations": "The database schema does not match this version",
    "worker": "The ingest worker is not running",
    "camera_health": "Camera health monitoring is not running",
    "delivery_reconciliation": "Missed-delivery checking is not running",
    "mcp": "Hermes cannot reach this service (MCP is off)",
    "config": "No cameras are configured",
}


def check_items(checks: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    items = []
    for name, check in checks.items():
        if check.get("ok"):
            continue
        detail = check.get("detail") or check.get("error") or "This check is failing."
        if name == "migrations":
            detail = (
                f"Database is at {check.get('current') or 'unknown'}, "
                f"expected {check.get('expected') or 'unknown'}."
            )
        items.append(
            _item(
                CRITICAL,
                CHECK_TITLES.get(name, f"{name} is failing"),
                str(detail),
                command="make db-check" if name in ("database", "integrity") else "make logs",
            )
        )
    return items


def _names(cameras: list[dict[str, Any]]) -> str:
    return ", ".join(c["name"] for c in cameras)


def camera_items(cameras: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items = []
    week = [c for c in cameras if c["recording_fault"] == "week"]
    if week:
        lines = [f"{c['name']} stored {c['stored']:,} of {c['triggers']:,}" for c in week]
        known = [c["last_event_at"] for c in week if c["last_event_at"]]
        items.append(
            _item(
                WARNING,
                f"{_count(len(week), 'camera')} detecting motion but storing almost nothing",
                f"In the last {_count(week[0]['window_days'], 'day')}: {'; '.join(lines)}. "
                "Usually Home Assistant is not getting a new picture.",
                since=min(known) if known else None,
                doc="docs/camera-event-images.md",
            )
        )
    day = [c for c in cameras if c["recording_fault"] == "day"]
    if day:
        lines = [f"{c['name']} lost {c['day_stale']:,} of {c['day_triggers']:,}" for c in day]
        items.append(
            _item(
                WARNING,
                f"{_count(len(day), 'camera')} losing events to late or missing pictures",
                f"In the last 24 hours: {'; '.join(lines)}.",
                doc="docs/camera-event-images.md",
            )
        )
    for status, wording in (
        (HealthStatus.OFFLINE, "offline"),
        (HealthStatus.DEGRADED, "only partly working"),
        (HealthStatus.UNKNOWN, "in an unknown state"),
    ):
        group = [c for c in cameras if c["status"] == status]
        if not group:
            continue
        since = [c["offline_since"] or c["checked_at"] for c in group]
        reasons = sorted({c["reason"] for c in group if c["reason"]})
        items.append(
            _item(
                WARNING,
                f"{_count(len(group), 'camera')} {wording}",
                f"{_names(group)}." + (f" {'; '.join(reasons)}" if reasons else ""),
                since=min((s for s in since if s), default=None),
                doc="docs/camera-health.md",
            )
        )
    return items


def reading_items(readings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items = []
    # Every measurement goes stale together when Home Assistant is away: one row.
    stale = [r for r in readings if r["status"] in ("stale", "never_synced")]
    if stale:
        per_sensor = Counter(r["sensor"] for r in stale)
        since = [r["confirmed_through"] for r in stale if r["confirmed_through"]]
        items.append(
            _item(
                WARNING,
                f"{_count(len(stale), 'sensor reading')} out of date",
                ", ".join(f"{name} ({n})" for name, n in per_sensor.items()) + ".",
                since=min(since, key=datetime.fromisoformat) if since else None,
                command="make sensors-status",
            )
        )
    absent = [r for r in readings if r["status"] in (SensorStatus.UNAVAILABLE, "unknown")]
    if absent:
        items.append(
            _item(
                WARNING,
                f"{_count(len(absent), 'sensor reading')} unavailable",
                ", ".join(f"{r['sensor']} {r['measurement']}" for r in absent) + ".",
                since=min((r["value_since"] for r in absent), key=datetime.fromisoformat),
                command="make sensors-status",
            )
        )
    for r in readings:
        if r["in_range"] is not False:
            continue
        limits = r["limits_now"]
        low, high, unit = limits["min"], limits["max"], r["unit"] or ""
        if low is not None and high is not None:
            expected = f"between {low:g} and {high:g}{unit}"
        elif low is not None:
            expected = f"at least {low:g}{unit}"
        else:
            expected = f"at most {high:g}{unit}"
        items.append(
            _item(
                WARNING,
                f"{r['sensor']}: {r['measurement']} out of range",
                f"Now {r['value']:g}{unit}; expected {expected}.",
                since=r["out_since"],
                command="make sensors-status",
            )
        )
    return items


def storage_items(storage: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    items = []
    total, free = storage["disk_total_bytes"], storage["disk_free_bytes"]
    if total and free is not None and free < DISK_FREE_MIN_FRACTION * total:
        items.append(
            _item(
                CRITICAL,
                "The disk is almost full",
                f"{free / total:.1%} free. New memories cannot be stored once it fills.",
            )
        )
    backup = storage["last_backup"]
    if backup is None:
        items.append(
            _item(
                WARNING,
                "Last full backup unknown",
                "No backup has been recorded yet. Backups made before the dashboard was "
                "added are not counted.",
                command="make backup",
            )
        )
    elif now - datetime.fromisoformat(backup["at"]) > BACKUP_MAX_AGE:
        items.append(
            _item(
                WARNING,
                f"No full backup in over {BACKUP_MAX_AGE.days} days",
                "Anything stored since then exists only in the live database.",
                since=backup["at"],
                command="make backup",
            )
        )
    return items


async def _pipeline_items(
    session: AsyncSession, state: AppState, repo: DashboardRepository, now: datetime
) -> list[dict[str, Any]]:
    items = []
    since = now - RECENT_WINDOW
    gaps = await DeliveryGapRepository(session).gaps_between(start=since, end=now)
    if gaps:
        cameras = state.cameras.cameras
        per = Counter(
            cameras[g.camera_key].name if g.camera_key in cameras else g.camera_key for g in gaps
        )
        items.append(
            _item(
                WARNING,
                f"{_count(len(gaps), 'trigger')} never arrived from Home Assistant",
                "In the last 24 hours: " + ", ".join(f"{k} ({n})" for k, n in per.items()) + ".",
                since=gaps[0].ha_trigger_at,
                doc="docs/event-pipeline.md",
            )
        )
    oldest = await repo.oldest_unfinished()
    if oldest is not None and now - oldest > QUEUE_MAX_AGE:
        items.append(
            _item(
                WARNING,
                "Events are waiting to be processed",
                f"The oldest has waited {round((now - oldest).total_seconds() / 60):,} minutes.",
                since=oldest,
                command="make logs",
            )
        )
    count, first = await repo.failed_deliveries(since=since)
    if count:
        items.append(
            _item(
                WARNING,
                f"{_count(count, 'event')} could not be processed",
                "Gave up after repeated attempts in the last 24 hours.",
                since=first,
                command="make logs",
            )
        )
    count, first = await repo.failed_analyses(since=since)
    if count:
        items.append(
            _item(
                WARNING,
                f"{_count(count, 'event')} stored without a description",
                "The vision model failed in the last 24 hours.",
                since=first,
                command="make vision-status",
            )
        )
    return items


def _verdict(items: list[dict[str, Any]]) -> str:
    severities = {i["severity"] for i in items}
    return CRITICAL if CRITICAL in severities else "attention" if severities else "healthy"


# --------------------------------------------------------------------------- #
# The two responses
# --------------------------------------------------------------------------- #


async def recent_events(
    events: EventService, state: AppState, camera: str | None = None
) -> list[dict[str, Any]]:
    """The newest events: one camera's, or a share from every source."""
    if camera is None:
        found = await events.recent_shared(limit=RECENT_EVENTS, per_source=RECENT_PER_SOURCE)
    else:
        found = await events.search_events(camera=camera, limit=RECENT_EVENTS)
    names = {k: c.name for k, c in state.cameras.cameras.items()}
    return [
        {
            "occurred_at": _iso(e.occurred_at),
            "camera": names.get(e.camera, e.camera) if e.camera else None,
            "event_type": e.event_type,
            "tags": e.tags,
            "identified_people": e.identified_people,
            "summary": e.summary,
            "analysis_status": e.analysis_status,
        }
        for e in map(EventBrief.of, found)
    ]


async def build_camera_events(state: AppState, camera: str) -> dict[str, Any]:
    async with session_scope(state.session_factory) as session:
        events = EventService(
            session, settings=state.settings, cameras=state.cameras, sensors=state.sensors
        )
        return {"camera": camera, "events": await recent_events(events, state, camera)}


async def build_summary(state: AppState, checks: dict[str, dict[str, Any]]) -> dict[str, Any]:
    now = now_utc()
    settings = state.settings
    result: dict[str, Any] = {
        "generated_at": now.isoformat(),
        "home": settings.home_name,
        "timezone": settings.display_timezone,
        "data": None,
    }
    items = check_items(checks)
    system: dict[str, Any] = {
        "checks": [{"name": k, "ok": bool(v.get("ok"))} for k, v in checks.items()],
        "schema": checks.get("migrations", {}).get("current"),
        "integrity": state.integrity_detail,
        "vision_provider": settings.vision_provider,
        "vision_model": settings.vision_model if settings.vision_provider != "mock" else None,
        "queue": None,
        "vision_failures_24h": None,
    }
    if checks["database"]["ok"]:
        async with session_scope(state.session_factory) as session:
            repo = DashboardRepository(session)
            events = EventService(
                session, settings=settings, cameras=state.cameras, sensors=state.sensors
            )
            system["queue"] = await DeliveryRepository(session).count_by_status()
            failures, _ = await repo.failed_analyses(since=now - RECENT_WINDOW)
            system["vision_failures_24h"] = failures
            storage = await _storage(state, repo, now)
            cameras = await _cameras(session, state, repo, await events.camera_health(), now)
            shown, readings = await _readings(session, state, now)
            recent = await recent_events(events, state)
            items += camera_items(cameras)
            items += reading_items(readings)
            items += await _pipeline_items(session, state, repo, now)
            items += storage_items(storage, now)
        result["data"] = {
            "storage": storage,
            "cameras": cameras,
            "readings": shown,
            "recent_events": recent,
        }
    items.sort(key=lambda i: i["severity"] != CRITICAL)  # stable: worst first
    return result | {"verdict": _verdict(items), "attention": items, "system": system}


async def build_history(session: AsyncSession, settings: Settings, span: str) -> dict[str, Any]:
    """Triggers per local day (or week), by what became of them."""
    repo = DashboardRepository(session)
    now = now_utc()
    zone = ZoneInfo(settings.display_timezone)
    today = now.astimezone(zone).date()
    if span == "all":
        first = await repo.first_delivery_at() or now
        first_day = first.astimezone(zone).date()
    else:
        first_day = today - timedelta(days=int(span.removesuffix("d")) - 1)
    start = ensure_utc(datetime.combine(first_day, time(), tzinfo=zone))

    period = "day" if (today - first_day).days < MAX_DAILY_COLUMNS else "week"
    edges = period_edges(start, now, period, settings.display_timezone)
    columns = [
        {
            "date": edge.astimezone(zone).date().isoformat(),
            "stored": 0,
            "rejected": 0,
            "other": 0,
        }
        for edge in edges[:-1]
    ]
    marks = [e.timestamp() for e in edges[:-1]]
    for bucket, disposition, n in await repo.delivery_buckets(start=start):
        column = columns[bisect_right(marks, bucket) - 1]
        if disposition == Disposition.ACCEPTED:
            column["stored"] += n
        elif disposition in (Disposition.REJECTED_STALE_IMAGE, Disposition.REJECTED_INVALID):
            column["rejected"] += n
        else:
            column["other"] += n
    return {
        "range": span,
        "period": period,
        "columns": columns,
        "events_by_type": await repo.events_by_type(start=start),
        "top_tags": await repo.top_tags(start=start, limit=TOP_TAGS),
    }
