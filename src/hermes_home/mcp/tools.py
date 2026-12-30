"""The MCP tool surface Hermes talks to.

Scope is deliberate. Hermes already owns Home Assistant's *current* state through
its own `ha_get_state` / `ha_list_entities` / `ha_call_service` tools, so nothing
here duplicates them: no entity passthrough, no service calls, no raw SQL, no
generic database access. What Hermes cannot get anywhere else is persistent
semantic history, so that is what this exposes.

One exception: `home_set_thermostat`. It is not a passthrough -- it can reach
only the ``climate.*`` entities configured as thermostats, only three climate
services, only setpoints inside configured limits, and it records every request
and reports what the device says afterwards. See services/thermostat_service.py.

Everything here is deterministic. No tool calls a language model. Hermes does the
reasoning and the prose; this hands it structured facts to reason over.

Tool names are an external contract -- they end up in Hermes' config and prompts,
so renaming one later means touching another system. They are prefixed `home_`
and are expected to be stable.
"""

from __future__ import annotations

import functools
import json
from datetime import datetime, timedelta
from typing import Annotated, Any

import structlog
from mcp_types import CallToolResult, TextContent
from pydantic import Field

from hermes_home.api.deps import AppState
from hermes_home.core.time import ensure_utc, now_utc, parse_ha_timestamp, to_display_tz
from hermes_home.domain.dto import EventBrief
from hermes_home.services.energy_service import PERIODS, EnergyService
from hermes_home.services.event_service import MAX_LIMIT, EventService
from hermes_home.services.sensor_service import SensorService
from hermes_home.services.thermostat_service import ThermostatService
from hermes_home.spatial import cameras_observing, coverage_of
from hermes_home.storage.engine import session_scope

logger = structlog.get_logger(__name__)


def _parse_time(value: str | None, *, field: str) -> datetime | None:
    if value is None:
        return None
    try:
        return parse_ha_timestamp(value)
    except ValueError as exc:
        raise ValueError(
            f"{field} must be ISO 8601 with a UTC offset, e.g. 2026-09-08T15:00:00Z"
        ) from exc


async def _coverage_blocks(
    svc: EventService,
    *,
    start: datetime | None,
    end: datetime | None,
    camera: str | None,
    zone: str | None,
) -> dict[str, Any]:
    """The two independent operational dimensions for a bounded, placed query.

    Attached automatically rather than left to a separate call: the caller must
    not be able to read ``events: []`` as "nothing happened" without also seeing
    whether anything was watching and whether what was seen reached us. Making
    either a separate tool Hermes has to remember to call would guarantee it is
    sometimes skipped -- and the one time it is skipped is the time it mattered.

    They are reported separately because they fail separately. On 2026-09-09
    every camera was healthy and four deliveries were lost in transit; a single
    merged "coverage" number would have had to pick one of those to report.
    """
    if start is None or end is None or (camera is None and zone is None):
        return {}
    blocks: dict[str, Any] = {}
    health = await svc.coverage_for(start=start, end=end, camera=camera, zone=zone)
    if health:
        blocks["camera_health_coverage"] = health.model_dump(mode="json")
    pipeline = await svc.pipeline_coverage_for(start=start, end=end, camera=camera, zone=zone)
    if pipeline:
        blocks["event_pipeline_coverage"] = pipeline.model_dump(mode="json")
    return blocks


def _long_date(value: datetime) -> str:
    """'Sunday 1 November 2026' -- the year spelled out, since that is what goes wrong."""
    return f"{value:%A} {value.day} {value:%B %Y}"


def _date_context(state: AppState, now: datetime) -> dict[str, Any]:
    """What today is, where the reader is. Shared by every query_context."""
    tz = state.settings.display_timezone
    local_now = to_display_tz(now, tz)
    return {
        "now_utc": now.isoformat(),
        "now_local": local_now.isoformat(),
        "today": _long_date(local_now),
        "timezone": tz,
    }


async def _query_context(
    svc: EventService,
    state: AppState,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> dict[str, Any]:
    """Today's date and when recording began, plus a note if the period is outside it.

    A model choosing dates for a question like "the evening of October 31" has
    to supply the year itself, and a local model will sometimes supply the wrong
    one. Measured here: asked about Oct 31 2026, Hermes searched Oct 31 2025,
    got zero events and "before health tracking", and correctly reported that
    nothing could be confirmed -- about a year in which nothing was recorded.
    Every answer was true; none of them pointed at the mistake.

    This changes no count, event or coverage value. It only puts the current
    date beside the answer, and says so plainly when the requested period ends
    before anything was recorded or starts after now.
    """
    tz = state.settings.display_timezone
    now = now_utc()
    first_event, health_from = await svc.history_start()
    context: dict[str, Any] = {
        **_date_context(state, now),
        "first_event_at": first_event.isoformat() if first_event else None,
        "health_tracking_from": health_from.isoformat() if health_from else None,
    }

    recorded_from = min((t for t in (first_event, health_from) if t is not None), default=None)
    if end is not None and recorded_from is not None and ensure_utc(end) < recorded_from:
        context["note"] = (
            f"Nothing is recorded for this period: it ends {ensure_utc(end).isoformat()}, "
            f"but this system began recording at {recorded_from.isoformat()} "
            f"({_long_date(to_display_tz(recorded_from, tz))}). Today is "
            f"{context['today']} ({tz}). If a recent period was meant, check the year and "
            "date used and ask again."
        )
    elif start is not None and ensure_utc(start) > now:
        context["note"] = (
            f"This period starts {ensure_utc(start).isoformat()}, which is after the "
            f"current time. Today is {context['today']} ({tz}). Check the year and date "
            "used and ask again."
        )
    return context


def _coverage_note(state: AppState, zone: str | None) -> dict[str, Any] | None:
    """Describe how well a zone is watched, for attaching to a query result."""
    if not zone:
        return None
    status = coverage_of(state.cameras, zone)
    watching = cameras_observing(state.cameras, zone)
    named = ", ".join(watching)

    if status == "none":
        note = (
            f"No camera watches {zone}. An absence of events says nothing about what "
            "happened there."
        )
    elif status == "partial":
        several = len(watching) > 1
        note = (
            f"{'Cameras' if several else 'Camera'} {named} "
            f"{'cover' if several else 'covers'} only part of {zone}; some of it is in "
            "no camera's view. An absence of events is weaker evidence here than in a "
            "fully covered zone."
        )
    else:
        note = f"{zone} is fully covered by {named}."

    return {"zone": zone, "status": status, "cameras": watching, "note": note}


#: The most text one tool result may carry. An agent spills a larger result to
#: disk and keeps only a preview, and Hermes scales that threshold to its model:
#: on a 64K-token model it is roughly 34K characters. A result over it costs a
#: round of file reading before any question can be answered, so list results
#: stay well under it and say plainly when they were cut.
MAX_RESULT_CHARS = 20_000


def _size(payload: Any) -> int:
    return len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False))


def _fit_events(result: dict[str, Any], key: str, *, hint: str) -> None:
    """Drop events from the end of ``result[key]`` until the result fits.

    The trimmed result says how many were left out and how to reach them, so a
    shortened list is never read as the whole of it.
    """
    events = result[key]
    total = len(events)
    if _size(result) <= MAX_RESULT_CHARS:
        return
    # Reserve room for the truncation note itself before trimming.
    budget = MAX_RESULT_CHARS - 600 - _size({**result, key: []})
    kept: list[Any] = []
    for event in events:
        budget -= _size(event) + 1
        if budget < 0:
            break
        kept.append(event)
    result[key] = kept
    if "count" in result:
        result["count"] = len(kept)
    result["truncated"] = {
        "returned": len(kept),
        "matched": total,
        "hint": hint.format(last=kept[-1]["occurred_at"] if kept else None),
    }


def _compact(result: dict[str, Any]) -> CallToolResult:
    """Send the result as one line of JSON rather than the library's indent=2.

    Indentation alone was a fifth of a large result. The structured content is
    unchanged; only the text copy a model reads gets smaller.
    """
    return CallToolResult(
        content=[
            TextContent(
                type="text", text=json.dumps(result, separators=(",", ":"), ensure_ascii=False)
            )
        ],
        structured_content=result,
    )


def register_tools(mcp: Any, state: AppState) -> None:
    """Attach every tool to ``mcp``, closing over the shared application state."""

    def service(session: Any) -> EventService:
        return EventService(
            session, settings=state.settings, cameras=state.cameras, sensors=state.sensors
        )

    def sensor_service(session: Any) -> SensorService:
        return SensorService(session, settings=state.settings, sensors=state.sensors)

    def tool(**kwargs: Any) -> Any:
        """``mcp.tool``, with every result sent as compact JSON."""

        def register(fn: Any) -> Any:
            @functools.wraps(fn)
            async def compacted(*args: Any, **kw: Any) -> Any:
                return _compact(await fn(*args, **kw))

            return mcp.tool(**kwargs)(compacted)

        return register

    # ----------------------------------------------------------------- #

    @tool(
        name="home_recent_events",
        title="Recent home events",
        description=(
            "THE DEFAULT TOOL for any question about what has happened around the home. "
            "Returns stored camera observations, newest first, with what was "
            "seen in each: a one-line summary, tags and the person/vehicle/animal/package "
            "counts. For every field of one event's analysis, call home_get_event with "
            "its uid. A long list is cut to stay small; `truncated` then says how many "
            "were left out and how to fetch them.\n\n"
            "Use it for questions like: 'What happened at the front door?', 'What "
            "happened recently?', 'Who or what was detected?', 'Did anyone come to the "
            "house?', 'Was a package delivered?', 'What happened while I was away?', "
            "'What camera activity occurred?'\n\n"
            "NOT for temperature, humidity or other sensor readings: use "
            "home_list_sensors (now) or home_sensor_history (past) for those. NOT for "
            "solar, battery, grid or electricity use: home_energy_status (now) or "
            "home_energy_history (past).\n\n"
            "Call this FIRST for such questions - do not inspect Home Assistant, "
            "containers, the filesystem, or the desktop to answer them. This is stored "
            "history; for the CURRENT state of a device, or to control one, use your "
            "Home Assistant tools instead (for the thermostat, home_thermostat_status "
            "and home_set_thermostat).\n\n"
            "Call it with NO arguments (or camera/zone only) unless the user named a "
            "time period. The default window is 24 hours; narrowing it to an hour makes "
            "an ordinary 'what happened' question return nothing.\n\n"
            "If the result is empty it reports latest_event_at and a hint naming the "
            "exact `minutes` value that reaches the most recent event - follow it rather "
            "than concluding there is no data or looking somewhere else.\n\n"
            "When camera or zone is given, a `coverage` block says whether those cameras "
            "were actually WORKING during the window. Never report an empty result as "
            "'nothing happened' without checking it: coverage.complete false means a "
            "camera was down, and null means nobody was recording health then. Both are "
            "different from 'all quiet'."
        ),
    )
    async def home_recent_events(
        minutes: Annotated[
            int,
            Field(
                description=(
                    "How far back to look, in minutes. Omit this unless the user named "
                    "a period; the 1440-minute (24 hour) default is the right choice "
                    "for an open-ended question. Increase it to reach older events."
                ),
                ge=1,
                le=525_600,
            ),
        ] = 1440,
        camera: Annotated[str | None, Field(description="Camera key, e.g. 'front_door'.")] = None,
        zone: Annotated[str | None, Field(description="Zone key, e.g. 'front_entry'.")] = None,
        limit: Annotated[int, Field(ge=1, le=MAX_LIMIT)] = 20,
    ) -> dict[str, Any]:
        async with session_scope(state.session_factory) as session:
            svc = service(session)
            window_end = now_utc()
            window_start = window_end - timedelta(minutes=minutes)
            events = await svc.recent_events(minutes=minutes, camera=camera, zone=zone, limit=limit)
            result: dict[str, Any] = {
                "window_minutes": minutes,
                "count": len(events),
                "events": [EventBrief.of(e).model_dump(mode="json") for e in events],
            }
            coverage = _coverage_note(state, zone)
            if coverage:
                result["field_of_view"] = coverage
            result.update(
                await _coverage_blocks(
                    svc, start=window_start, end=window_end, camera=camera, zone=zone
                )
            )
            result["query_context"] = await _query_context(svc, state)
            if not events:
                # An empty window is the moment a caller is most likely to give
                # up on this tool and go looking elsewhere. Say what does exist.
                latest = await svc.latest_event_time(camera=camera, zone=zone)
                result["latest_event_at"] = latest.isoformat() if latest else None
                if latest is not None:
                    age_minutes = int((now_utc() - latest).total_seconds() // 60)
                    result["hint"] = (
                        f"No events in the last {minutes} minutes, but the most recent "
                        f"matching event was {latest.isoformat()} "
                        f"({age_minutes} minutes ago). Call this tool again with "
                        f"minutes={age_minutes + 60} to include it."
                    )
                else:
                    result["hint"] = (
                        "No matching events are stored at all. Check "
                        "home_describe_home for unobserved_zones: a zone no camera "
                        "watches records nothing, which is not the same as nothing "
                        "having happened."
                    )
            _fit_events(
                result,
                "events",
                hint=(
                    "Older events in the window were left out to keep this result small. "
                    "For them, call home_search_events with end_time={last}."
                ),
            )
        # zone included: without it a zone-filtered empty result is
        # indistinguishable from a broken query when reading the trail.
        logger.info(
            "mcp.home_recent_events",
            minutes=minutes,
            returned=len(events),
            camera=camera,
            zone=zone,
        )
        return result

    @tool(
        name="home_search_events",
        title="Search home events",
        description=(
            "Search stored home observations by time range, camera, zone, event type or "
            "tag. Use when the question names a specific period, place or thing: "
            "'What happened yesterday afternoon?', 'Was there anyone at the driveway on "
            "Tuesday?', 'When was the last package delivery?', 'Show me every person "
            "detection this week.'\n\n"
            "For an open-ended 'what happened' with no time bound, prefer "
            "home_recent_events. This is stored history, not live device state.\n\n"
            "Times are ISO 8601 and must carry a UTC offset (2026-09-08T15:00:00Z). "
            "event_type matches by prefix, so 'camera.' matches every camera event. "
            "Tags are ANDed; available tags include person_present, package_present, "
            "vehicle_present, animal_present.\n\n"
            "Use `person` for 'when did Alice get home?': it matches names the cameras' own "
            "recognition reported. Recognition often misses people, so no match means "
            "'not recognised', never 'was not here'; a match can also be wrong. Say the "
            "camera identified them rather than stating it as certain.\n\n"
            "When the search is time-bounded AND filtered by camera or zone, a `coverage` "
            "block reports whether those cameras were working across that period. An "
            "empty event list with coverage.complete false or null does NOT mean nothing "
            "happened - say what was actually unobserved.\n\n"
            "Every result carries query_context with today's date and when recording "
            "began. If it has a `note`, the period you asked about is outside the "
            "recorded history (often a wrong year): fix the dates and ask again "
            "rather than reporting the empty result."
        ),
    )
    async def home_search_events(
        start_time: Annotated[
            str | None, Field(description="Inclusive start, ISO 8601, e.g. 2026-09-08T00:00:00Z.")
        ] = None,
        end_time: Annotated[str | None, Field(description="Inclusive end, ISO 8601.")] = None,
        camera: Annotated[str | None, Field(description="Camera key.")] = None,
        zone: Annotated[str | None, Field(description="Zone key.")] = None,
        event_type: Annotated[
            str | None, Field(description="Prefix match, e.g. 'camera.person_detected'.")
        ] = None,
        tags: Annotated[
            list[str] | None, Field(description="All listed tags must be present.")
        ] = None,
        person: Annotated[
            str | None,
            Field(description="Name reported by a camera's recognition; full name, any case."),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=MAX_LIMIT)] = 50,
    ) -> dict[str, Any]:
        start = _parse_time(start_time, field="start_time")
        end = _parse_time(end_time, field="end_time")
        if start and end and start > end:
            raise ValueError("start_time must not be after end_time")

        async with session_scope(state.session_factory) as session:
            svc = service(session)
            events = await svc.search_events(
                start=start,
                end=end,
                camera=camera,
                zone=zone,
                event_type=event_type,
                tags=tags,
                person=person,
                limit=limit,
            )
            operational = await _coverage_blocks(
                svc, start=start, end=end, camera=camera, zone=zone
            )
            context = await _query_context(svc, state, start=start, end=end)
        logger.info(
            "mcp.home_search_events",
            returned=len(events),
            camera=camera,
            zone=zone,
            event_type=event_type,
            by_person=person is not None,
        )
        result: dict[str, Any] = {
            "count": len(events),
            "events": [EventBrief.of(e).model_dump(mode="json") for e in events],
        }
        if person and not events:
            result["hint"] = (
                "No event in this search names that person. Cameras recognise people only "
                "some of the time, so this does not show they were absent. Search again "
                "without `person` to see unidentified people."
            )
        coverage = _coverage_note(state, zone)
        if coverage:
            result["field_of_view"] = coverage
        result.update(operational)
        result["query_context"] = context
        _fit_events(
            result,
            "events",
            hint=(
                "Older matching events were left out to keep this result small. For "
                "them, search again with end_time={last}."
            ),
        )
        return result

    @tool(
        name="home_get_event",
        title="Get one home event",
        description=(
            "Full detail for one event by its uid, including every field of the "
            "structured observation. Use after home_recent_events or home_search_events "
            "when you need more than the summary of a specific event."
        ),
    )
    async def home_get_event(
        uid: Annotated[str, Field(description="Event uid from a search result.")],
    ) -> dict[str, Any]:
        async with session_scope(state.session_factory) as session:
            event = await service(session).get_event(uid)
        if event is None:
            return {"found": False, "uid": uid, "event": None}
        return {"found": True, "uid": uid, "event": event.model_dump(mode="json")}

    @tool(
        name="home_list_zones",
        title="List home zones",
        description=(
            "Every zone of the property, how zones connect, and which cameras observe "
            "each. Use to translate a place the user named ('the driveway', 'out back') "
            "into a zone key for the other tools, or to check whether anything watches "
            "an area before reporting that nothing happened there."
        ),
    )
    async def home_list_zones() -> dict[str, Any]:
        async with session_scope(state.session_factory) as session:
            zones = await service(session).list_zones()
        return {"count": len(zones), "zones": [z.model_dump(mode="json") for z in zones]}

    @tool(
        name="home_describe_home",
        title="Describe the home",
        description=(
            "The layout of the property: zones, their relationships, the cameras and what "
            "each observes, and which zones nothing watches. Use for 'what can you see?', "
            "'which cameras are there?', 'is the backyard covered?'\n\n"
            "Each camera reports current_health alongside what it observes. These are "
            "different facts: observes/partial_coverage say where a camera POINTS, "
            "current_health says whether it is WORKING. A camera can be configured to "
            "watch the backyard and be offline right now.\n\n"
            "Two fields qualify what silence means. unobserved_zones: no camera "
            "watches it at all, so an absence of events says nothing about what "
            "happened. partially_observed_zones: a camera sees only part of it, so an "
            "absence is weaker evidence than in a fully covered zone. In both cases "
            "say what is actually known instead of reporting an all-clear."
        ),
    )
    async def home_describe_home() -> dict[str, Any]:
        async with session_scope(state.session_factory) as session:
            home = await service(session).describe_home()
        return home.model_dump(mode="json")

    @tool(
        name="home_list_cameras",
        title="List cameras and their health",
        description=(
            "Every camera, what it watches, and whether it is CURRENTLY WORKING. Use for "
            "'are all my cameras working?', 'which cameras are offline?', 'is the "
            "backyard camera up?', 'when did the driveway camera last see anything?'\n\n"
            "status is healthy | degraded | offline | unknown. unknown genuinely means "
            "not determinable - Home Assistant unreachable, monitoring disabled, or the "
            "health data gone stale (see `reason`) - and must never be reported as "
            "working. degraded means reachable but its event-image entity is "
            "unavailable, so it would not produce an analyzable frame.\n\n"
            "last_event_at is NOT a health signal. A camera with no events for days may "
            "be perfectly healthy in a quiet week; do not infer a fault from silence.\n\n"
            "This is current state. For whether a camera was working during some past "
            "period, use home_coverage."
        ),
    )
    async def home_list_cameras(
        camera: Annotated[
            str | None, Field(description="One camera key; omit for all of them.")
        ] = None,
    ) -> dict[str, Any]:
        async with session_scope(state.session_factory) as session:
            svc = service(session)
            views = await svc.camera_health(camera)
            pipeline = {v.key: await svc.pipeline_health(v.key) for v in views}
        if camera is not None and not views:
            return {"count": 0, "cameras": [], "error": f"no camera configured as {camera!r}"}
        by_status: dict[str, int] = {}
        for view in views:
            by_status[view.status] = by_status.get(view.status, 0) + 1
        logger.info("mcp.home_list_cameras", returned=len(views), camera=camera)
        cameras: list[dict[str, Any]] = []
        for v in views:
            row = v.model_dump(mode="json")
            row["event_pipeline_health"] = pipeline[v.key].model_dump(mode="json")
            cameras.append(row)
        return {"count": len(views), "by_status": by_status, "cameras": cameras}

    @tool(
        name="home_coverage",
        title="Historical camera coverage",
        description=(
            "Whether a camera or zone was actually being WATCHED during a past period. "
            "Use to qualify any negative answer about the past: 'did I have coverage of "
            "the backyard last night?', 'was the driveway camera up between 2 and 6 AM?', "
            "'can I trust that nothing happened out back?'\n\n"
            "complete is three-valued and the difference matters:\n"
            "  true  - confirmed watched throughout\n"
            "  false - a known gap; see coverage_gaps\n"
            "  null  - CANNOT BE DETERMINED, not 'fine'. Health was not being recorded "
            "then: before this feature was deployed, while the service was down, or "
            "while Home Assistant was unreachable. Never report null as an all-clear.\n\n"
            "For a zone, complete true means AT LEAST ONE camera covering that zone was "
            "working throughout - not that all of them were. field_of_view is a separate "
            "fact about where cameras point, and may still be partial or none even when "
            "coverage is complete: the equipment worked, but it never saw all of the area.\n\n"
            "Every result carries query_context with today's date and when recording "
            "began. If it has a `note`, the period you asked about is outside the "
            "recorded history (often a wrong year): fix the dates and ask again "
            "rather than reporting the empty result."
        ),
    )
    async def home_coverage(
        start_time: Annotated[str, Field(description="Inclusive start, ISO 8601 with offset.")],
        end_time: Annotated[str, Field(description="Inclusive end, ISO 8601 with offset.")],
        camera: Annotated[str | None, Field(description="Camera key. One of camera/zone.")] = None,
        zone: Annotated[str | None, Field(description="Zone key. One of camera/zone.")] = None,
    ) -> dict[str, Any]:
        start = _parse_time(start_time, field="start_time")
        end = _parse_time(end_time, field="end_time")
        if start is None or end is None:
            raise ValueError("both start_time and end_time are required")
        if start > end:
            raise ValueError("start_time must not be after end_time")
        if (camera is None) == (zone is None):
            # Returned rather than raised: the server hides exception text, and
            # a caller that cannot see what it got wrong cannot correct it.
            return {
                "error": "give exactly one of camera or zone",
                "coverage": None,
            }

        async with session_scope(state.session_factory) as session:
            svc = service(session)
            view = await svc.coverage_for(start=start, end=end, camera=camera, zone=zone)
            pipeline = await svc.pipeline_coverage_for(
                start=start, end=end, camera=camera, zone=zone
            )
            context = await _query_context(svc, state, start=start, end=end)
        if view is None:
            return {
                "error": f"no camera configured as {camera!r}",
                "camera_health_coverage": None,
            }
        logger.info(
            "mcp.home_coverage",
            camera=camera,
            zone=zone,
            health_complete=view.complete,
            pipeline_complete=pipeline.complete if pipeline else None,
        )
        result: dict[str, Any] = {"camera_health_coverage": view.model_dump(mode="json")}
        if pipeline:
            result["event_pipeline_coverage"] = pipeline.model_dump(mode="json")
        result["query_context"] = context
        return result

    @tool(
        name="home_summarize_activity",
        title="Summarize home activity",
        description=(
            "Aggregate counts for a period, plus the events in chronological order. Use "
            "for questions about a whole span rather than a single event: 'Summarize "
            "today's activity', 'What happened around the house today?', 'How many "
            "events happened this morning?', 'How busy was the front door this week?'\n\n"
            "Defaults to the last 24 hours. Returns structured counts only, never prose "
            "- write the narrative yourself from these numbers.\n\n"
            "With a zone or camera, a `coverage` block reports whether those cameras were "
            "working across the period. A count of zero with incomplete coverage is not a "
            "quiet period; disclose the gap.\n\n"
            "Every result carries query_context with today's date and when recording "
            "began. If it has a `note`, the period you asked about is outside the "
            "recorded history (often a wrong year): fix the dates and ask again "
            "rather than reporting the empty result."
        ),
    )
    async def home_summarize_activity(
        start_time: Annotated[
            str | None, Field(description="ISO 8601. Defaults to 24 hours before end_time.")
        ] = None,
        end_time: Annotated[str | None, Field(description="ISO 8601. Defaults to now.")] = None,
        zone: Annotated[str | None, Field(description="Restrict to one zone key.")] = None,
        camera: Annotated[str | None, Field(description="Restrict to one camera key.")] = None,
        limit: Annotated[int, Field(ge=1, le=MAX_LIMIT)] = 100,
    ) -> dict[str, Any]:
        end = _parse_time(end_time, field="end_time") or now_utc()
        start = _parse_time(start_time, field="start_time") or (end - timedelta(hours=24))
        if start > end:
            raise ValueError("start_time must not be after end_time")

        async with session_scope(state.session_factory) as session:
            svc = service(session)
            summary = await svc.summarize_activity(
                start=ensure_utc(start), end=ensure_utc(end), zone=zone, limit=limit
            )
            operational = await _coverage_blocks(
                svc, start=ensure_utc(start), end=ensure_utc(end), camera=camera, zone=zone
            )
            context = await _query_context(svc, state, start=start, end=end)
        logger.info("mcp.home_summarize_activity", event_count=summary.event_count, zone=zone)
        result = summary.model_dump(mode="json")
        note = _coverage_note(state, zone)
        if note:
            result["field_of_view"] = note
        result.update(operational)
        result["query_context"] = context
        _fit_events(
            result,
            "timeline",
            hint=(
                "The timeline was cut to keep this result small; the counts still cover "
                "every event. For later events, call home_search_events with "
                "start_time={last}."
            ),
        )
        return result

    # ----------------------------------------------------------------- #
    # Sensors
    # ----------------------------------------------------------------- #

    @tool(
        name="home_list_sensors",
        title="Current sensor readings",
        description=(
            "THE TOOL for any temperature, humidity or sensor-battery question. Every "
            "thermometer and other sensor, where it is, and its LATEST reading per "
            "measurement (temperature, humidity, battery...), with the configured target "
            "range and whether the reading is in it. Use for 'how warm is the gecko "
            "enclosure?', 'what's the bedroom humidity?', 'do any sensor batteries need "
            "changing?', 'are all the temperatures OK?'\n\n"
            "status is ok | unavailable | unknown | no_record | stale | never_synced. "
            "Only ok is a current reading. stale means this service has not confirmed "
            "the value recently - report the value with its confirmed_through time, not "
            "as current. in_range is null whenever it cannot be judged; never report "
            "null as fine. limits_now is the range in force at this moment (a night "
            "range may differ from the day one).\n\n"
            "kind is thermostat for a thermostat (its own temperature and humidity, "
            "plus setpoint and heating) and sensor for a standalone thermometer. When "
            "the user asks about 'the thermostat', use the kind: thermostat entry; "
            "for what it is set to or whether it is heating now, use "
            "home_thermostat_status.\n\n"
            "Energy systems (solar, home battery, grid) are left out unless named, and "
            "listed under energy_systems_omitted: use home_energy_status for those.\n\n"
            "For how a reading changed over time, or whether it left its range during "
            "a period, use home_sensor_history."
        ),
    )
    async def home_list_sensors(
        sensor: Annotated[
            str | None, Field(description="Sensor key, name or alias; omit for all.")
        ] = None,
        zone: Annotated[str | None, Field(description="Only sensors in this zone key.")] = None,
    ) -> dict[str, Any]:
        async with session_scope(state.session_factory) as session:
            svc = sensor_service(session)
            keys, error = svc.resolve(sensor=sensor, zone=zone)
            if error:
                return {"count": 0, "sensors": [], "error": error}
            omitted: list[str] = []
            if sensor is None:
                keys, omitted = svc.set_aside_energy(keys)
            sensors = await svc.current(keys)
        logger.info("mcp.home_list_sensors", returned=len(sensors), sensor=sensor, zone=zone)
        return {
            "count": len(sensors),
            "sensors": sensors,
            **(
                {
                    "energy_systems_omitted": omitted,
                    # A model that starts here needs the next step, not a name.
                    "hint": "For solar, home battery, grid or electricity use, call "
                    "home_energy_status (now) or home_energy_history (kWh over a period).",
                }
                if omitted
                else {}
            ),
            "query_context": _date_context(state, now_utc()),
        }

    @tool(
        name="home_sensor_history",
        title="Sensor history",
        description=(
            "How one measurement (default temperature) of a sensor behaved over a past "
            "period: lowest and highest with when, time-weighted average, a trend in "
            "round-numbered buckets, every span OUTSIDE its target range (start, end, "
            "how far out), and every span where the value is NOT KNOWN. Use for 'was the "
            "gecko enclosure ever too cold last night?', 'how warm did the bedroom get "
            "this week?', 'when did the humidity drop?'\n\n"
            "Defaults to the last 24 hours. Times are ISO 8601 with a UTC offset; "
            "results are in local time.\n\n"
            "Unknown time is excluded from every number and listed under `unknown` with "
            "a reason (unavailable: Home Assistant lost the sensor; no_record: nothing "
            "was recorded; before_record: before history begins; not_yet_synced). An "
            "out_of_range list that is empty while unknown has spans means 'in range "
            "whenever it was known', not 'in range throughout' - say so. "
            "out_of_range is null when no target range is configured.\n\n"
            "Also for the POWER (not energy) of an energy system over time - 'when did "
            "we use the most power?' - and its battery level or grid connection; "
            "home_energy_status lists the sensor key and measurements. For kWh use "
            "home_energy_history."
        ),
    )
    async def home_sensor_history(
        sensor: Annotated[
            str | None, Field(description="Sensor key, name or alias. One of sensor/zone.")
        ] = None,
        zone: Annotated[
            str | None, Field(description="Zone key: every sensor located there.")
        ] = None,
        measurement: Annotated[
            str, Field(description="e.g. temperature, humidity, battery.")
        ] = "temperature",
        start_time: Annotated[
            str | None, Field(description="ISO 8601. Defaults to 24 hours before end_time.")
        ] = None,
        end_time: Annotated[str | None, Field(description="ISO 8601. Defaults to now.")] = None,
        max_buckets: Annotated[int, Field(ge=1, le=96)] = 24,
    ) -> dict[str, Any]:
        now = now_utc()
        end = _parse_time(end_time, field="end_time") or now
        start = _parse_time(start_time, field="start_time") or (end - timedelta(hours=24))
        if start >= end:
            raise ValueError("start_time must be before end_time")
        # The future is not unknown, it has not happened: stop the window at now
        # rather than reporting the rest of it as a gap in the record.
        clamped = end > now
        end = min(end, now)
        if start >= end:
            return {"error": "the whole period is in the future", "series": []}
        if (sensor is None) == (zone is None):
            return {"error": "give exactly one of sensor or zone", "series": []}

        async with session_scope(state.session_factory) as session:
            svc = sensor_service(session)
            keys, error = svc.resolve(sensor=sensor, zone=zone)
            if error:
                return {"error": error, "series": []}
            result_series = await svc.history(
                keys, measurement, start=start, end=end, max_buckets=max_buckets
            )
        context = _date_context(state, now)
        context["start"] = to_display_tz(start, state.settings.display_timezone).isoformat()
        context["end"] = to_display_tz(end, state.settings.display_timezone).isoformat()
        if clamped:
            context["end_clamped_to_now"] = True
        begins = [s["record_begins_at"] for s in result_series if s.get("record_begins_at")]
        if result_series and len(begins) < len(result_series):
            context["note"] = "Some sensors have no recorded history yet."
        elif begins and all(parse_ha_timestamp(b) >= ensure_utc(end) for b in begins):
            context["note"] = (
                f"This period ends before sensor history begins ({min(begins)}). Today is "
                f"{context['today']}. If a recent period was meant, check the year and date."
            )
        logger.info(
            "mcp.home_sensor_history",
            sensor=sensor,
            zone=zone,
            measurement=measurement,
            returned=len(result_series),
        )
        return {"series": result_series, "query_context": context}

    # ----------------------------------------------------------------- #
    # Thermostat -- the one tool here that changes a device
    # ----------------------------------------------------------------- #

    def thermostat_service() -> ThermostatService:
        # Built per call: at registration time the state may not exist yet.
        return ThermostatService(
            session_factory=state.session_factory,
            settings=state.settings,
            sensors=state.sensors,
            ha_client=state.ha_client,
        )

    @tool(
        name="home_thermostat_status",
        title="Thermostat status",
        description=(
            "THE TOOL for 'what is the thermostat set to?', 'is the heat on?', 'what "
            "mode is it in?'. Reads the thermostat live from Home Assistant: mode "
            "(heat/cool/heat_cool/off), action (heating/cooling/idle/off - whether it "
            "is running right now), setpoint (or setpoint_low/high in heat_cool), the "
            "temperature and humidity it measures, preset (eco overrides the "
            "setpoint), the limits Hermes may set within, and the last few changes "
            "requested through home_set_thermostat.\n\n"
            "For the PAST - how warm it was, what it was set to, how long the heat "
            "ran - use home_sensor_history with the thermostat as sensor and "
            "measurement temperature, humidity, setpoint or heating (heating's mean "
            "is the fraction of the time the heat was running)."
        ),
    )
    async def home_thermostat_status(
        thermostat: Annotated[
            str | None, Field(description="Thermostat key, name or alias; omit for all.")
        ] = None,
    ) -> dict[str, Any]:
        thermostats = thermostat_service()
        keys, error = thermostats.resolve(thermostat)
        if error:
            return {"count": 0, "thermostats": [], "error": error}
        result = [await thermostats.status(k) for k in keys]
        logger.info("mcp.home_thermostat_status", thermostat=thermostat, returned=len(result))
        return {
            "count": len(result),
            "thermostats": result,
            "query_context": _date_context(state, now_utc()),
        }

    @tool(
        name="home_set_thermostat",
        title="Set the thermostat",
        description=(
            "CHANGES the thermostat. Only do this when the user has asked for the "
            "change. Give any of: temperature (a single setpoint, in heat or cool "
            "mode), low and high (in heat_cool mode), mode (heat, cool, heat_cool, "
            "off, as allowed), preset (e.g. 'none' to leave eco). They may be "
            "combined, e.g. mode='heat' with temperature=68.\n\n"
            "Requests outside the configured limits, or that the thermostat would "
            "ignore (a setpoint while it is off or in eco), are REFUSED with the "
            "reason and nothing is sent - tell the user why, and do not retry with a "
            "different value they did not ask for.\n\n"
            "outcome is confirmed (the thermostat now reports the change), "
            "unconfirmed (accepted but not yet reported - say so; do not claim it "
            "worked), refused, or failed. `after` is what the thermostat reports, "
            "not what was asked for. Every request is recorded."
        ),
    )
    async def home_set_thermostat(
        thermostat: Annotated[
            str | None,
            Field(description="Thermostat key, name or alias. May be omitted if there is one."),
        ] = None,
        temperature: Annotated[
            float | None, Field(description="Single setpoint, in the thermostat's unit.")
        ] = None,
        low: Annotated[float | None, Field(description="heat_cool: heat to at least this.")] = None,
        high: Annotated[float | None, Field(description="heat_cool: cool to at most this.")] = None,
        mode: Annotated[str | None, Field(description="heat, cool, heat_cool or off.")] = None,
        preset: Annotated[
            str | None, Field(description="A preset the thermostat supports, e.g. eco or none.")
        ] = None,
    ) -> dict[str, Any]:
        thermostats = thermostat_service()
        keys, error = thermostats.resolve(thermostat)
        if error:
            return {"outcome": "refused", "changed": False, "error": error}
        if len(keys) > 1:
            return {
                "outcome": "refused",
                "changed": False,
                "error": "more than one thermostat; name one of " + ", ".join(keys),
            }
        result = await thermostats.set(
            keys[0], temperature=temperature, low=low, high=high, mode=mode, preset=preset
        )
        result["query_context"] = _date_context(state, now_utc())
        return result

    # ----------------------------------------------------------------- #
    # Energy -- read-only
    # ----------------------------------------------------------------- #

    def energy_service() -> EnergyService:
        return EnergyService(
            session_factory=state.session_factory,
            settings=state.settings,
            sensors=state.sensors,
            ha_client=state.ha_client,
        )

    @tool(
        name="home_energy_status",
        title="Energy right now",
        description=(
            "THE TOOL for solar, home battery and grid RIGHT NOW: 'what is the battery "
            "doing?', 'how much solar are we making?', 'how much power is the house "
            "using?', 'are we on the grid?', 'how full is the Powerwall?', 'how much "
            "solar is expected today or tomorrow?'\n\n"
            "Read live from Home Assistant. power_w has one entry per direction, each "
            "zero or more: solar, home, grid_import, grid_export, battery_charge, "
            "battery_discharge. battery_level_percent, grid_connected, "
            "solar_forecast_kwh, and other live values such as the operating mode "
            "follow. A value that could not be read is null and named under problems "
            "- say it is unknown, never zero.\n\n"
            "today is energy so far today in kWh from stored history, up to its end "
            "time (a few minutes ago). For any other period use home_energy_history. "
            "history_measurements are the names home_sensor_history accepts for this "
            "system, e.g. grid_connected to find outages (its out_of_range spans).\n\n"
            "Read-only: nothing here changes the battery or its settings."
        ),
    )
    async def home_energy_status(
        system: Annotated[
            str | None, Field(description="Energy system key, name or alias; omit for all.")
        ] = None,
    ) -> dict[str, Any]:
        energy = energy_service()
        keys, error = energy.resolve(system)
        if error:
            return {"count": 0, "systems": [], "error": error}
        result = [await energy.status(k) for k in keys]
        logger.info("mcp.home_energy_status", system=system, returned=len(result))
        return {
            "count": len(result),
            "systems": result,
            "query_context": _date_context(state, now_utc()),
        }

    @tool(
        name="home_energy_history",
        title="Energy over a period",
        description=(
            "THE TOOL for how much energy (kWh) over a past period: 'how much solar did "
            "we make yesterday?', 'how much did we buy from the grid this week?', 'how "
            "much did the house use last month?', 'how did solar compare with the "
            "forecast?'\n\n"
            "Returns kwh per flow (solar, home, grid_import, grid_export, "
            "battery_charge, battery_discharge) for the whole window under total, and "
            "for each hour, day, week or month under periods (local calendar). Use "
            "these figures; do not add up periods yourself. Defaults to today so far. "
            "For whole days, start and end at local midnight.\n\n"
            "complete: false means part of that window is not known. The figure then "
            "covers only known_from to known_to (under covers): give it with those "
            "times, never as the full amount. kwh null means nothing is known, not "
            "zero. partial: true marks a calendar period the window cuts short, such "
            "as today.\n\n"
            "self_powered_percent and solar_used_at_home_percent are estimates from "
            "the totals. solar_forecast_kwh on a day is what was forecast just before "
            "it began."
        ),
    )
    async def home_energy_history(
        start_time: Annotated[
            str | None, Field(description="ISO 8601 with offset. Defaults to today's midnight.")
        ] = None,
        end_time: Annotated[str | None, Field(description="ISO 8601. Defaults to now.")] = None,
        period: Annotated[
            str, Field(description="auto, hour, day, week or month. auto suits the window.")
        ] = "auto",
        system: Annotated[
            str | None, Field(description="Energy system key, name or alias; omit for all.")
        ] = None,
    ) -> dict[str, Any]:
        now = now_utc()
        end = _parse_time(end_time, field="end_time") or now
        clamped = end > now
        end = min(end, now)
        start = _parse_time(start_time, field="start_time")
        energy = energy_service()
        if start is None:
            start = energy.local_midnight(end)
        elif start >= now:
            return {"error": "the whole period is in the future", "systems": []}
        if start > end:
            raise ValueError("start_time must be before end_time")
        if period not in PERIODS:
            return {"error": f"period must be one of {', '.join(PERIODS)}", "systems": []}
        keys, error = energy.resolve(system)
        if error:
            return {"error": error, "systems": []}
        result = [await energy.history(k, start=start, end=end, period=period) for k in keys]
        context = _date_context(state, now)
        if clamped:
            context["end_clamped_to_now"] = True
        begins = [r["record_begins_at"] for r in result if r.get("record_begins_at")]
        if not begins:
            context["note"] = "No energy history is recorded yet."
        elif all(parse_ha_timestamp(b) >= ensure_utc(end) for b in begins):
            context["note"] = (
                f"This period ends before energy history begins ({min(begins)}). Today is "
                f"{context['today']}. If a recent period was meant, check the year and date."
            )
        logger.info("mcp.home_energy_history", system=system, period=period, returned=len(result))
        return {"systems": result, "query_context": context}
