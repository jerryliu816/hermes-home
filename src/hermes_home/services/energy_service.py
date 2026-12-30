"""Solar, home battery and grid: what they are doing now, and how much over time.

An energy system is a sensor with an ``energy:`` block, so its readings are
synced and stored like any other's. What this adds is meaning: which
measurement is which flow, meters answered by how far they advanced, and
calendar periods in the house's own timezone.

Read-only. Nothing here, or in the Home Assistant client, can change a battery's
mode or reserve.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import async_sessionmaker

from hermes_home.clients.home_assistant import EntityState, HomeAssistantClient
from hermes_home.config import EnergyConfig, SensorConfig, SensorsConfig, Settings
from hermes_home.core.errors import HomeAssistantError
from hermes_home.core.time import ensure_utc, now_utc, to_display_tz
from hermes_home.sensors import series
from hermes_home.sensors.recorder import classify
from hermes_home.sensors.series import Advance, Step
from hermes_home.services.sensor_service import stale_after_seconds, to_steps
from hermes_home.storage.engine import session_scope
from hermes_home.storage.models import SensorStatus
from hermes_home.storage.repositories import SensorRepository

PERIODS = ("auto", "hour", "day", "week", "month")

#: Rows in one answer. Keeps the result inside what an agent reads in one go.
MAX_PERIODS = 75

#: How long before midnight the "tomorrow" forecast is read. Forecast entities
#: roll over at midnight, and not all to the second.
_FORECAST_LEAD = timedelta(minutes=5)


def _r(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits) + 0.0


def _second(value: datetime | None) -> datetime | None:
    return None if value is None else value.replace(microsecond=0)


def _next_boundary(local: datetime, period: str) -> datetime:
    """The next local calendar boundary after ``local``, whatever DST does."""
    zone = local.tzinfo
    if period == "hour":
        # In UTC, so the repeated or skipped hour is a real hour of its own.
        # Whole-hour alignment is applied to the local clock.
        into = timedelta(minutes=local.minute, seconds=local.second)
        utc = ensure_utc(local) - into + timedelta(hours=1)
        return utc.astimezone(zone)
    day = local.date()
    if period == "day":
        day += timedelta(days=1)
    elif period == "week":
        day += timedelta(days=7 - day.weekday())
    else:
        day = (day.replace(day=1) + timedelta(days=32)).replace(day=1)
    return datetime.combine(day, time(), tzinfo=zone)


def period_edges(start: datetime, end: datetime, period: str, tz: str) -> list[datetime]:
    """``start``, each local calendar boundary inside the window, and ``end``. UTC."""
    zone = ZoneInfo(tz)
    edges = [ensure_utc(start)]
    while True:
        following = ensure_utc(_next_boundary(edges[-1].astimezone(zone), period))
        if following >= end:
            return [*edges, ensure_utc(end)]
        edges.append(following)


def choose_period(start: datetime, end: datetime) -> str:
    span = end - start
    if span <= timedelta(days=2):
        return "hour"
    if span <= timedelta(days=62):
        return "day"
    return "week" if span <= timedelta(days=366) else "month"


class EnergyService:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker,
        settings: Settings,
        sensors: SensorsConfig,
        ha_client: HomeAssistantClient,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._sensors = sensors
        self._ha = ha_client
        self._tz = settings.display_timezone

    def _local(self, value: datetime | None) -> str | None:
        return to_display_tz(value, self._tz).isoformat() if value is not None else None

    def local_midnight(self, moment: datetime) -> datetime:
        """The start of the local day containing ``moment``."""
        zone = ZoneInfo(self._tz)
        return ensure_utc(datetime.combine(moment.astimezone(zone).date(), time(), tzinfo=zone))

    def resolve(self, system: str | None) -> tuple[list[str], str | None]:
        """Energy system keys matching a key/name/alias (all when None), or an error."""
        found = self._sensors.energy_systems()
        if not found:
            return [], "no energy system is configured (a sensor with an energy: block)"
        if system is None:
            return sorted(found), None
        wanted = system.strip().casefold()
        for key, cfg in found.items():
            if wanted in {n.casefold() for n in (key, cfg.name, *cfg.aliases)}:
                return [key], None
        return [], (
            f"no energy system called {system!r}; configured energy systems: "
            + ", ".join(sorted(found))
        )

    def _cfg(self, key: str) -> tuple[SensorConfig, EnergyConfig]:
        cfg = self._sensors.sensors[key]
        assert cfg.energy is not None
        return cfg, cfg.energy

    def _header(self, key: str, cfg: SensorConfig) -> dict[str, Any]:
        return {
            "key": key,
            "name": cfg.name,
            "aliases": list(cfg.aliases),
            "zone": cfg.location,
        }

    # ----------------------------------------------------------------- #
    # Now
    # ----------------------------------------------------------------- #

    async def status(self, key: str) -> dict[str, Any]:
        """Live from Home Assistant, plus today's totals from the stored record."""
        cfg, energy = self._cfg(key)
        wanted = {
            cfg.measurements[name].entity
            for role, name in energy.roles()
            if not role.startswith("totals.")
        } | set(energy.live.values())
        states = await self._read(sorted(wanted))
        problems: dict[str, str] = {}

        def measure(role: str, name: str, unit: str) -> float | None:
            m = cfg.measurements[name]
            state = states[m.entity]
            if isinstance(state, str):
                problems[role] = state
                return None
            if m.attribute is not None:
                raw, reported = str(state.attributes.get(m.attribute)), m.unit
            else:
                raw, reported = state.state, state.attributes.get("unit_of_measurement")
            value, status = classify(raw, m.states)
            if value is not None and m.states is None:
                value = series.convert(value, reported, unit)
                if value is None:
                    status = series.UNIT_MISMATCH
            if status != SensorStatus.OK:
                problems[role] = status
            return value

        def forecast(role: str, names: list[str]) -> float | None:
            planes = [measure(f"forecast.{role}", n, "kWh") for n in names]
            return None if None in planes else _r(sum(planes))

        power = {f: _r(measure(f"power.{f}", n, "W"), 0) for f, n in energy.power.items()}
        level = connected = None
        if energy.battery_level is not None:
            level = _r(measure("battery_level", energy.battery_level, "%"), 1)
        if energy.grid_connected is not None:
            value = measure("grid_connected", energy.grid_connected, "")
            connected = None if value is None else value > 0
        expected = {
            role: forecast(role, names)
            for role in ("today", "remaining_today", "tomorrow")
            if (names := getattr(energy.forecast, role))
        }
        other: dict[str, Any] = {}
        for label, entity in energy.live.items():
            state = states[entity]
            shown = unit = None
            if isinstance(state, str):
                problems[label] = state
            elif state.state in ("unavailable", "unknown", ""):
                problems[label] = state.state or "unknown"
            else:
                shown, unit = state.state, state.attributes.get("unit_of_measurement")
            other[label] = {"value": shown, "unit": unit}

        now = now_utc()
        today = await self.history(key, start=self.local_midnight(now), end=now, period="day")
        return self._header(key, cfg) | {
            "now": {
                "power_w": power,
                "battery_level_percent": level,
                "grid_connected": connected,
                "solar_forecast_kwh": expected or None,
                "other": other,
                "problems": problems,
            },
            "today": today["total"],
            "history_measurements": sorted(n for n, m in cfg.measurements.items() if not m.total),
        }

    async def _read(self, entities: list[str]) -> dict[str, EntityState | str]:
        """Each entity's state, or the error code that stands in for it."""

        async def one(entity: str) -> EntityState | str:
            try:
                return await self._ha.get_entity_state(entity)
            except HomeAssistantError as exc:
                return exc.code

        return dict(zip(entities, await asyncio.gather(*map(one, entities)), strict=True))

    # ----------------------------------------------------------------- #
    # Over a period
    # ----------------------------------------------------------------- #

    async def history(
        self, key: str, *, start: datetime, end: datetime, period: str = "auto"
    ) -> dict[str, Any]:
        """kWh per flow over the window, and over each calendar period within it."""
        cfg, energy = self._cfg(key)
        resolution = max(cfg.measurements[n].every_minutes or 5 for n in energy.totals.values())
        # Meters are read once per interval, so a finer window would claim a
        # precision the record does not have.
        start = series.floor_to(ensure_utc(start), resolution)
        end = series.floor_to(ensure_utc(end), resolution)

        async with session_scope(self._session_factory) as session:
            repo = SensorRepository(session)
            syncs = {f: await repo.sync_state(key, n) for f, n in energy.totals.items()}
            horizons = {f: s.synced_through if s else None for f, s in syncs.items()}
            end = self._settle_end(cfg, energy, horizons, start, end)
            begins = [await repo.first_known_at(key, n) for n in energy.totals.values()]
            if period == "auto":
                period = choose_period(start, end)
            result = self._header(key, cfg) | {
                "record_begins_at": self._local(min((b for b in begins if b), default=None)),
                "period": period,
                "resolution_minutes": resolution,
            }
            edges = period_edges(start, end, period, self._tz) if start < end else [start, start]
            if len(edges) - 1 > MAX_PERIODS:
                return result | {
                    "error": f"{len(edges) - 1} {period} periods is more than {MAX_PERIODS}; "
                    "use a longer period (or auto), or a shorter window",
                    "total": None,
                    "periods": [],
                }
            per_flow: dict[str, list[Advance]] = {}
            whole: dict[str, Advance] = {}
            for flow, name in energy.totals.items():
                rows = await repo.states_between(key, name, start=start, end=end)
                steps = to_steps(rows, "kWh")
                through = horizons[flow]
                per_flow[flow] = series.advances(steps, edges, known_through=through)
                [whole[flow]] = series.advances(steps, [start, end], known_through=through)
            forecasts = await self._day_ahead(repo, key, energy, edges) if period == "day" else {}

        zone = ZoneInfo(self._tz)
        periods: list[dict[str, Any]] = []
        for i, opens in enumerate(edges[:-1]):
            closes = edges[i + 1]
            row = {"start": self._local(opens)}
            before = ensure_utc(_next_boundary(opens.astimezone(zone), period))
            # A calendar period the window cuts short, at either end.
            begins_period = i > 0 or self._is_boundary(opens, period)
            if closes != before or not begins_period:
                row |= {"end": self._local(closes), "partial": True}
            row |= self._figures({f: a[i] for f, a in per_flow.items()})
            if opens in forecasts:
                row["solar_forecast_kwh"] = _r(forecasts[opens])
            periods.append(row)
        return result | {
            "total": {"start": self._local(start), "end": self._local(end)} | self._figures(whole),
            "periods": periods,
        }

    def _is_boundary(self, moment: datetime, period: str) -> bool:
        just_before = (moment - timedelta(seconds=1)).astimezone(ZoneInfo(self._tz))
        return ensure_utc(_next_boundary(just_before, period)) == moment

    def _settle_end(
        self,
        cfg: SensorConfig,
        energy: EnergyConfig,
        horizons: dict[str, datetime | None],
        start: datetime,
        end: datetime,
    ) -> datetime:
        """``end``, or the sync point when it is only normally behind.

        "Today so far" always reaches past the last sync by some minutes. Ending
        the window where the record does is a complete answer about a slightly
        shorter time; anything longer is a real gap, and is left to show as one.
        """
        if None in horizons.values():
            return end
        horizon = min(h for h in horizons.values() if h is not None)
        allowed = max(
            stale_after_seconds(self._settings, cfg.measurements[n]) for n in energy.totals.values()
        )
        lag = (now_utc() - horizon).total_seconds()
        return horizon if start < horizon < end and lag <= allowed else end

    def _figures(self, flows: dict[str, Advance]) -> dict[str, Any]:
        complete = all(a.complete for a in flows.values())
        if all(a.amount is None for a in flows.values()):
            return {"complete": False, "kwh": None}
        out: dict[str, Any] = {
            "complete": complete,
            "kwh": {flow: _r(a.amount) for flow, a in flows.items()},
        }
        if not complete:
            # Flows usually share one known span; group them so it is said once.
            # To the second: HA stamps entities of one device microseconds apart.
            covers: dict[tuple[datetime | None, datetime | None], list[str]] = {}
            for flow, a in flows.items():
                if not a.complete:
                    covers.setdefault((_second(a.known_from), _second(a.known_to)), []).append(flow)
            out["covers"] = [
                {"flows": f, "known_from": self._local(a), "known_to": self._local(b)}
                for (a, b), f in covers.items()
            ]
        out |= self._shares(flows)
        return out

    @staticmethod
    def _shares(flows: dict[str, Advance]) -> dict[str, float | None]:
        """Estimates from totals alone, or None when an input is not fully known.

        They cannot see grid energy that went through the battery, so they are
        exact only while the battery charges from solar and is not exported.
        """

        def share(whole: str, less: str) -> float | None:
            a, b = flows.get(whole), flows.get(less)
            if a is None or b is None or not (a.complete and b.complete):
                return None
            if not a.amount or a.amount <= 0 or b.amount is None:
                return None
            return _r(min(max((a.amount - b.amount) / a.amount, 0.0), 1.0) * 100, 0)

        return {
            "self_powered_percent": share("home", "grid_import"),
            "solar_used_at_home_percent": share("solar", "grid_export"),
        }

    async def _day_ahead(
        self, repo: SensorRepository, key: str, energy: EnergyConfig, edges: list[datetime]
    ) -> dict[datetime, float | None]:
        """Solar forecast for each whole day, as it stood just before the day began."""
        names = energy.forecast.tomorrow
        days = [e for e in edges[:-1] if self._is_boundary(e, "day")]
        if not names or not days:
            return {}
        totals: dict[datetime, float | None] = dict.fromkeys(days, 0.0)
        for name in names:
            sync = await repo.sync_state(key, name)
            rows = await repo.states_between(
                key, name, start=days[0] - _FORECAST_LEAD, end=days[-1]
            )
            steps: list[Step] = to_steps(rows, "kWh")
            for day in days:
                value = series.value_at(
                    steps, day - _FORECAST_LEAD, known_through=sync.synced_through if sync else None
                )
                so_far = totals[day]
                totals[day] = None if value is None or so_far is None else so_far + value
        return totals
