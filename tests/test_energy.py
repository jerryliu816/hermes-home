"""Energy systems: thinned readings, meters, calendar periods, MCP surface.

As with the other sensors, most of these are about what must NOT happen: energy
lost by thinning, a gap averaged over, half a day passed off as a whole one, or
an unknown flow reported as zero.
"""

from __future__ import annotations

import itertools
import random
from datetime import UTC, datetime, timedelta

import pytest

from hermes_home.api.deps import AppState
from hermes_home.clients.home_assistant import EntityState
from hermes_home.config import SensorsConfig
from hermes_home.core.errors import HomeAssistantError
from hermes_home.core.time import now_utc
from hermes_home.sensors import series
from hermes_home.sensors.recorder import classify
from hermes_home.sensors.series import Segment, Step
from hermes_home.services.energy_service import EnergyService, period_edges
from hermes_home.storage.engine import create_verification_engine, session_scope
from hermes_home.storage.models import SensorState, SensorSyncState
from hermes_home.vision.mock import MockVisionProvider
from tests.test_sensors import HistoryHA, call, recorder, stored, sync_all

FLOWS = ("solar", "home", "grid_import", "grid_export", "battery_charge", "battery_discharge")


def energy_raw() -> dict:
    measurements: dict = {
        f"{f}_energy": {"entity": f"sensor.{f}_energy", "total": True, "every_minutes": 15}
        for f in FLOWS
    }
    measurements |= {
        f"{f}_power": {"entity": f"sensor.{f}_power", "every_minutes": 5} for f in FLOWS
    }
    measurements |= {
        "battery_level": {"entity": "sensor.level"},
        "grid": {
            "entity": "binary_sensor.grid",
            "states": {"on": 1, "off": 0},
            "range": {"min": 1},
        },
        "tomorrow_east": {"entity": "sensor.tomorrow_east"},
        "tomorrow_west": {"entity": "sensor.tomorrow_west"},
    }
    return {
        "sensors": {
            "plant": {
                "name": "House Battery",
                "aliases": ["powerwall"],
                "location": "garage",
                "energy": {
                    "totals": {f: f"{f}_energy" for f in FLOWS},
                    "power": {f: f"{f}_power" for f in FLOWS},
                    "battery_level": "battery_level",
                    "grid_connected": "grid",
                    "forecast": {"tomorrow": ["tomorrow_east", "tomorrow_west"]},
                    "live": {"mode": "select.mode"},
                },
                "measurements": measurements,
            },
            "attic": {
                "name": "Thermometer",
                "location": "garage",
                "measurements": {"temperature": {"entity": "sensor.t"}},
            },
        }
    }


def at(hour: int, minute: int = 0, second: int = 0, day: int = 1) -> datetime:
    return datetime(2026, 11, day, hour, minute, second, tzinfo=UTC)


def ok(when: datetime, value: float) -> Step:
    return Step(when, value, "ok")


def gone(when: datetime) -> Step:
    return Step(when, None, "unavailable")


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


def test_a_complete_energy_block_validates() -> None:
    cfg = SensorsConfig.model_validate(energy_raw())
    assert list(cfg.energy_systems()) == ["plant"]
    assert cfg.sensors["plant"].kind == "energy" and cfg.sensors["attic"].kind == "sensor"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda s: s["energy"]["totals"].update(solar="nope"), "unknown measurement"),
        (lambda s: s["energy"]["totals"].update(sun="solar_energy"), "not one of"),
        (lambda s: s["energy"]["totals"].update(solar="solar_power"), "must have total"),
        (lambda s: s["energy"]["power"].update(solar="solar_energy"), "must not have total"),
        (lambda s: s["energy"]["totals"].pop("solar"), "no entry in energy.totals"),
        (lambda s: s["measurements"]["grid"].update(every_minutes=5), "average text states"),
        (lambda s: s["measurements"]["solar_power"].update(every_minutes=7), "every_minutes"),
        (lambda s: s["energy"]["forecast"].update(tomorrow=["nope"]), "unknown measurement"),
        (
            lambda s: s.update(
                thermostat={"entity": "climate.x", "setpoint": {"min": 60, "max": 70}}
            ),
            "both a thermostat and energy",
        ),
    ],
)
def test_a_role_that_does_not_fit_is_rejected(change, message) -> None:
    raw = energy_raw()
    change(raw["sensors"]["plant"])
    with pytest.raises(ValueError, match=message):
        SensorsConfig.model_validate(raw)


# --------------------------------------------------------------------------- #
# Thinning
# --------------------------------------------------------------------------- #


def joules(steps: list[Step], start: datetime, end: datetime) -> float:
    segs = series.segments(steps, start=start, end=end, known_through=end)
    return sum(s.value * s.seconds for s in segs if s.value is not None)


def test_thinning_power_preserves_energy_and_gaps() -> None:
    rng = random.Random(7)
    start, end = at(0), at(6)
    steps, when = [], start
    while when < end:
        steps.append(gone(when) if rng.random() < 0.15 else ok(when, rng.uniform(0, 9000)))
        when += timedelta(seconds=rng.uniform(5, 700))
    thinned = series.thin(steps, end=end, minutes=5, total=False)
    assert joules(thinned, start, end) == pytest.approx(joules(steps, start, end), rel=1e-6)

    def gaps(s: list[Step]) -> list[dict]:
        return series.unknown_spans(series.segments(s, start=start, end=end, known_through=end))

    assert gaps(thinned) == gaps(steps) and gaps(steps)
    assert all(a.started_at < b.started_at for a, b in itertools.pairwise(thinned))


def test_thinning_keeps_one_value_per_interval() -> None:
    steps = [ok(at(0) + timedelta(seconds=30 * i), float(i % 7)) for i in range(120)]
    thinned = series.thin(steps, end=at(1), minutes=5, total=False)
    assert [s.started_at for s in thinned] == [at(0, 5 * i) for i in range(12)]


def test_thinning_a_meter_is_exact_at_every_boundary() -> None:
    steps = [ok(at(0) + timedelta(seconds=30 * i + 11), 100 + i * 0.01) for i in range(240)]
    thinned = series.thin(steps, end=at(1), minutes=15, total=True)
    for minute in (15, 30, 45):
        moment = at(0, minute)
        assert series.value_at(thinned, moment, known_through=at(1)) == series.value_at(
            steps, moment, known_through=at(1)
        )
    assert thinned[-1].started_at == at(1)  # the end itself, not 15 minutes before it


def test_power_and_energy_units_convert_within_their_kind_only() -> None:
    assert series.convert(1.5, "kW", "W") == 1500
    assert series.convert(1500, "Wh", "kWh") == 1.5
    assert series.convert(1, "kWh", "W") is None
    assert series.convert(1, "%", "kWh") is None


def test_an_idle_battery_is_not_minus_zero() -> None:
    assert str(classify("-0.0")[0]) == "0.0"


# --------------------------------------------------------------------------- #
# Single-pass buckets agree with the straightforward definition
# --------------------------------------------------------------------------- #


def test_buckets_match_the_definition() -> None:
    rng = random.Random(3)
    start, end = at(0, 3), at(9, 41)
    steps, when = [], at(1)
    while when < end:
        steps.append(gone(when) if rng.random() < 0.2 else ok(when, rng.uniform(-5, 5)))
        when += timedelta(seconds=rng.uniform(1, 2500))
    segs = series.segments(steps, start=start, end=end, known_through=at(9))
    width, got = series.buckets(segs, start=start, end=end, max_buckets=24)
    cursor, expected = start, []
    while cursor < end:
        stop = min(cursor + width, end)
        inside = [
            Segment(max(s.start, cursor), min(s.end, stop), s.value, s.status)
            for s in segs
            if s.end > cursor and s.start < stop
        ]
        stats = series.summarize(inside)
        expected.append(
            {"_start": cursor} | {k: stats[k] for k in ("min", "mean", "max", "known_fraction")}
        )
        cursor = stop
    assert got == expected


# --------------------------------------------------------------------------- #
# Meters
# --------------------------------------------------------------------------- #


def moved(steps: list[Step], *edges: datetime, through: datetime | None = None):
    return series.advances(steps, list(edges), known_through=through or edges[-1])


def test_a_gap_inside_the_window_loses_no_energy() -> None:
    steps = [ok(at(0), 10), gone(at(1)), ok(at(3), 14), ok(at(4), 15)]
    [a] = moved(steps, at(0), at(5))
    assert (a.amount, a.complete) == (5, True)


def test_a_gap_at_the_edge_is_not_complete() -> None:
    steps = [ok(at(0), 10), ok(at(1), 12), gone(at(2))]
    [a] = moved(steps, at(0), at(5))
    assert (a.amount, a.complete, a.known_to) == (2, False, at(2))
    [a] = moved([ok(at(3), 10), ok(at(4), 11)], at(0), at(5))
    assert (a.amount, a.complete, a.known_from) == (1, False, at(3))


def test_an_unknown_window_is_none_not_zero() -> None:
    [a] = moved([], at(0), at(1))
    assert (a.amount, a.complete) == (None, False)
    [a] = moved([ok(at(0), 5)], at(2), at(3), through=at(1))
    assert a.amount is None


def test_a_meter_reset_counts_from_zero_but_a_dip_is_noise() -> None:
    [a] = moved([ok(at(0), 10), ok(at(1), 12), ok(at(2), 1)], at(0), at(3))
    assert a.amount == 3
    [a] = moved([ok(at(0), 100), ok(at(1), 99.9), ok(at(2), 101)], at(0), at(3))
    assert a.amount == pytest.approx(1)


def test_adjacent_windows_add_up_to_the_whole() -> None:
    steps = [ok(at(0, m), m / 7) for m in range(0, 60, 5)]
    parts = moved(steps, at(0), at(0, 20), at(0, 40), at(1))
    [whole] = moved(steps, at(0), at(1))
    assert sum(p.amount for p in parts) == pytest.approx(whole.amount)


@pytest.mark.parametrize(("day", "month", "hours"), [(8, 3, 23), (1, 11, 25), (15, 6, 24)])
def test_local_days_follow_daylight_saving(day, month, hours) -> None:
    tz = "America/Los_Angeles"
    start = datetime(2026, month, day, 12, tzinfo=UTC) - timedelta(days=1)
    edges = period_edges(start, start + timedelta(days=3), "day", tz)
    lengths = [b - a for a, b in itertools.pairwise(edges)]
    assert timedelta(hours=hours) in lengths
    hourly = period_edges(edges[1], edges[2], "hour", tz)
    assert {b - a for a, b in itertools.pairwise(hourly)} == {timedelta(hours=1)}


def test_weeks_and_months_start_on_local_boundaries() -> None:
    edges = period_edges(at(0, day=4), at(0, day=25), "week", "UTC")
    assert [e.day for e in edges] == [4, 9, 16, 23, 25]
    edges = period_edges(at(0, day=4), datetime(2027, 1, 9, tzinfo=UTC), "month", "UTC")
    assert [(e.month, e.day) for e in edges] == [(11, 4), (12, 1), (1, 1), (1, 9)]


# --------------------------------------------------------------------------- #
# Recorder
# --------------------------------------------------------------------------- #


async def test_a_fast_sensor_is_stored_once_per_interval(session_factory, settings) -> None:
    ha = HistoryHA()
    ha.units["sensor.solar_power"] = "W"
    begin = now_utc() - timedelta(hours=2)
    for i in range(240):
        ha.record("sensor.solar_power", begin + timedelta(seconds=30 * i), str(1000 + i))
    rec = recorder(session_factory, settings, SensorsConfig.model_validate(energy_raw()), ha)
    await rec.sync_once()
    rows = [r for r in await stored(session_factory, "plant", "solar_power") if r.value is not None]
    assert 22 <= len(rows) <= 25
    assert all(r.started_at.minute % 5 == 0 and r.started_at.second == 0 for r in rows[1:])

    async with session_scope(session_factory) as session:
        sync = await session.get(SensorSyncState, ("plant", "solar_power"))
        assert sync.synced_through.minute % 5 == 0 and sync.synced_through.second == 0
    calls = len(ha.history_calls)
    await rec.sync_once()
    again = await stored(session_factory, "plant", "solar_power")
    assert len([r for r in again if r.value is not None]) - len(rows) in (0, 1)
    # Nothing is asked of HA for an interval that is not over yet.
    asked = [e for e, _ in ha.history_calls[calls:]]
    assert asked.count("sensor.solar_power") <= 1


# --------------------------------------------------------------------------- #
# MCP
# --------------------------------------------------------------------------- #


class LiveHA(HistoryHA):
    """HistoryHA whose live reads can fail one entity at a time."""

    def __init__(self) -> None:
        super().__init__()
        self.live: dict[str, tuple[str, str | None]] = {}
        self.broken: set[str] = set()

    async def get_entity_state(self, entity_id: str) -> EntityState:
        if entity_id in self.broken:
            raise HomeAssistantError("ha_not_found", "gone")
        if entity_id in self.live:
            state, unit = self.live[entity_id]
            return EntityState(entity_id, state, {"unit_of_measurement": unit}, None, None)
        return await super().get_entity_state(entity_id)


@pytest.fixture
def live_ha() -> LiveHA:
    ha = LiveHA()
    for flow in FLOWS:
        ha.live[f"sensor.{flow}_power"] = ("0.0", "W")
        ha.live[f"sensor.{flow}_energy"] = ("0", "kWh")
        ha.units[f"sensor.{flow}_energy"] = "kWh"
    ha.live["sensor.solar_power"] = ("2.5", "kW")
    ha.live["sensor.level"] = ("78.8", "%")
    ha.live["binary_sensor.grid"] = ("on", None)
    ha.live["select.mode"] = ("self_consumption", None)
    ha.live["sensor.tomorrow_east"] = ("4", "kWh")
    ha.live["sensor.tomorrow_west"] = ("6.5", "kWh")
    return ha


@pytest.fixture
def energy_state(session_factory, settings, home_config, cameras_config, live_ha) -> AppState:
    return AppState(
        settings=settings,
        home=home_config,
        cameras=cameras_config,
        sensors=SensorsConfig.model_validate(energy_raw()),
        engine=create_verification_engine(settings.database_url),
        session_factory=session_factory,
        ha_client=live_ha,
        vision=MockVisionProvider(),
    )


@pytest.fixture
async def energy_mcp(energy_state):
    from hermes_home.mcp.server import create_mcp_server

    return create_mcp_server(energy_state)


async def meter(state: AppState, name: str, readings: list[tuple[datetime, float]]) -> None:
    """Store a measurement directly, synced through now."""
    async with session_scope(state.session_factory) as session:
        for when, value in readings:
            session.add(
                SensorState(
                    sensor_key="plant",
                    measurement=name,
                    started_at=when,
                    value=value,
                    status="ok",
                    unit="kWh",
                )
            )
        session.add(
            SensorSyncState(
                sensor_key="plant",
                measurement=name,
                entity_id="sensor.x",
                synced_through=now_utc(),
                first_synced_at=now_utc(),
                unit="kWh",
            )
        )


async def test_status_is_live_and_names_each_direction(energy_mcp) -> None:
    out = await call(energy_mcp, "home_energy_status", {"system": "Powerwall"})
    [system] = out["systems"]
    now = system["now"]
    assert now["power_w"]["solar"] == 2500 and set(now["power_w"]) == set(FLOWS)
    assert now["battery_level_percent"] == 78.8 and now["grid_connected"] is True
    assert now["solar_forecast_kwh"] == {"tomorrow": 10.5}
    assert now["other"]["mode"]["value"] == "self_consumption"
    assert now["problems"] == {}
    assert system["today"]["kwh"] is None  # nothing stored: unknown, not zero
    assert "solar_power" in system["history_measurements"]
    assert "solar_energy" not in system["history_measurements"]


async def test_one_failed_read_is_null_with_a_reason(energy_mcp, live_ha) -> None:
    live_ha.broken = {"sensor.solar_power", "sensor.tomorrow_west"}
    live_ha.live["sensor.home_power"] = ("unavailable", "W")
    out = await call(energy_mcp, "home_energy_status")
    now = out["systems"][0]["now"]
    assert now["power_w"]["solar"] is None and now["power_w"]["home"] is None
    assert now["power_w"]["grid_import"] == 0
    # One roof plane missing makes the forecast unknown, not smaller.
    assert now["solar_forecast_kwh"] == {"tomorrow": None}
    assert now["problems"] == {
        "power.solar": "ha_not_found",
        "power.home": "unavailable",
        "forecast.tomorrow": "ha_not_found",
    }


async def test_history_reports_days_totals_and_forecast(energy_mcp, energy_state) -> None:
    svc = EnergyService(
        session_factory=energy_state.session_factory,
        settings=energy_state.settings,
        sensors=energy_state.sensors,
        ha_client=energy_state.ha_client,
    )
    today = svc.local_midnight(now_utc())
    d2, d1 = (
        svc.local_midnight(today - timedelta(hours=30)),
        svc.local_midnight(today - timedelta(hours=6)),
    )
    noon = timedelta(hours=12)
    daily = {
        "solar": (10, 20),
        "home": (20, 20),
        "grid_import": (15, 5),
        "grid_export": (5, 5),
        "battery_charge": (0, 0),
        "battery_discharge": (0, 0),
    }
    for flow, (first, second) in daily.items():
        await meter(
            energy_state,
            f"{flow}_energy",
            [
                (d2 - noon, 100.0),
                (d2 + noon, 100.0 + first),
                (d1 + noon, 100.0 + first + second),
            ],
        )
    for name in ("tomorrow_east", "tomorrow_west"):
        await meter(energy_state, name, [(d2 - noon, 4.0), (d2 + noon, 9.0), (d1 + noon, 1.0)])

    out = await call(
        energy_mcp,
        "home_energy_history",
        {"start_time": d2.isoformat(), "end_time": today.isoformat(), "period": "day"},
    )
    [system] = out["systems"]
    assert system["total"]["complete"] is True
    assert system["total"]["kwh"]["solar"] == 30
    one, two = system["periods"]
    assert (one["kwh"]["solar"], two["kwh"]["solar"]) == (10, 20)
    assert (one["self_powered_percent"], two["self_powered_percent"]) == (25, 75)
    assert (one["solar_used_at_home_percent"], two["solar_used_at_home_percent"]) == (50, 75)
    assert (one["solar_forecast_kwh"], two["solar_forecast_kwh"]) == (8, 18)
    assert "partial" not in one and "covers" not in one


async def test_a_first_partial_day_is_not_passed_off_as_a_whole_one(
    energy_mcp, energy_state
) -> None:
    end = series.floor_to(now_utc() - timedelta(days=2), 60)
    begins = end - timedelta(hours=2)
    for i, flow in enumerate(FLOWS):
        # HA stamps the entities of one device microseconds apart.
        begins += timedelta(microseconds=i)
        await meter(
            energy_state, f"{flow}_energy", [(begins, 50.0), (begins + (end - begins) / 2, 53.0)]
        )
    out = await call(
        energy_mcp,
        "home_energy_history",
        {"start_time": (end - timedelta(hours=10)).isoformat(), "end_time": end.isoformat()},
    )
    total = out["systems"][0]["total"]
    assert total["complete"] is False and total["kwh"]["solar"] == 3
    [covers] = total["covers"]
    assert datetime.fromisoformat(covers["known_from"]) == begins.replace(microsecond=0)
    assert covers["flows"] == list(FLOWS)
    assert total["self_powered_percent"] is None
    assert out["systems"][0]["periods"][0]["kwh"] is None  # unknown, not zero


async def test_history_through_the_recorder_reaches_the_sync_point(
    energy_mcp, energy_state, live_ha
) -> None:
    begin = now_utc() - timedelta(hours=3)
    for flow in FLOWS:
        for i in range(360):
            live_ha.record(f"sensor.{flow}_energy", begin + timedelta(seconds=30 * i), f"{i / 100}")
    await sync_all(energy_state, live_ha)
    start = series.floor_to(begin, 60) + timedelta(hours=1)
    out = await call(energy_mcp, "home_energy_history", {"start_time": start.isoformat()})
    total = out["systems"][0]["total"]
    # "So far" ends at the last sync rather than being reported as a gap.
    assert total["complete"] is True
    hours = (
        datetime.fromisoformat(total["end"]) - datetime.fromisoformat(total["start"])
    ).total_seconds() / 3600
    assert total["kwh"]["home"] == pytest.approx(hours * 1.2, abs=0.02)


async def test_too_many_periods_is_refused_with_a_way_forward(energy_mcp) -> None:
    start = (now_utc() - timedelta(days=30)).isoformat()
    out = await call(energy_mcp, "home_energy_history", {"start_time": start, "period": "hour"})
    assert "longer period" in out["systems"][0]["error"]
    out = await call(energy_mcp, "home_energy_history", {"period": "fortnight"})
    assert "period must be" in out["error"]


async def test_the_largest_answer_stays_small(energy_mcp, energy_state) -> None:
    from hermes_home.mcp.tools import MAX_RESULT_CHARS, _size

    end = series.floor_to(now_utc() - timedelta(hours=1), 60)
    start = end - timedelta(hours=74)
    for flow in FLOWS:
        readings = [(start + timedelta(hours=i), 1000 + i * 1.23) for i in range(75)]
        await meter(energy_state, f"{flow}_energy", readings)
    out = await call(
        energy_mcp,
        "home_energy_history",
        {"start_time": start.isoformat(), "end_time": end.isoformat(), "period": "hour"},
    )
    assert len(out["systems"][0]["periods"]) == 74
    assert _size(out) < MAX_RESULT_CHARS


async def test_energy_does_not_bury_the_thermometers(energy_mcp) -> None:
    out = await call(energy_mcp, "home_list_sensors")
    assert [s["key"] for s in out["sensors"]] == ["attic"]
    assert out["energy_systems_omitted"] == ["plant"]
    assert "home_energy_status" in out["hint"] and "home_energy_history" in out["hint"]
    out = await call(energy_mcp, "home_list_sensors", {"sensor": "powerwall"})
    assert out["sensors"][0]["kind"] == "energy"


async def test_a_meter_has_no_average(energy_mcp) -> None:
    out = await call(
        energy_mcp, "home_sensor_history", {"sensor": "plant", "measurement": "solar_energy"}
    )
    assert "home_energy_history" in out["series"][0]["error"]


async def test_no_energy_system_says_so(energy_mcp, energy_state) -> None:
    energy_state.sensors = SensorsConfig()
    out = await call(energy_mcp, "home_energy_status")
    assert "no energy system" in out["error"]
