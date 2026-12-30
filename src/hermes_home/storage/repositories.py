"""Data access. Everything that touches the database goes through here.

The interesting piece is :meth:`DeliveryRepository.claim_next`. Claiming a job is
a single atomic UPDATE, which buys two things at once: two workers cannot take
the same delivery, and a delivery abandoned by a crashed worker becomes eligible
again the moment its lease expires -- crash recovery falls out of the same query
that does normal dispatch, with no separate reaper to write or forget.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import JSON, Integer, Row, cast, delete, func, or_, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from hermes_home.core.ids import new_uid
from hermes_home.core.time import ensure_utc, now_utc
from hermes_home.storage.models import (
    CameraDeliveryGap,
    CameraHealth,
    CameraHealthInterval,
    CameraPipelineState,
    DeliveryGapReason,
    DeliveryStatus,
    Event,
    EventAnalysis,
    EventDelivery,
    EventTag,
    Incident,
    SensorState,
    SensorSyncState,
    ThermostatChange,
)


class DeliveryRepository:
    """The inbound audit log, which is also the durable work queue."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def enqueue(
        self,
        *,
        source: str,
        delivery_key: str,
        correlation_id: str,
        raw_body: dict[str, Any],
        received_at: datetime | None = None,
    ) -> EventDelivery:
        """Persist an accepted webhook. Committed before the HTTP 202 goes out."""
        moment = ensure_utc(received_at or now_utc())
        delivery = EventDelivery(
            uid=new_uid(),
            received_at=moment,
            source=source,
            delivery_key=delivery_key,
            correlation_id=correlation_id,
            status=DeliveryStatus.PENDING,
            attempts=0,
            next_attempt_at=moment,
            raw_body=raw_body,
        )
        self._session.add(delivery)
        await self._session.flush()
        return delivery

    async def claim_next(self, *, lease_seconds: int) -> EventDelivery | None:
        """Atomically take the oldest runnable delivery, or return None.

        Runnable means either genuinely pending and due, or stuck in
        ``processing`` past its lease -- which is precisely the state a worker
        killed mid-job leaves behind.
        """
        moment = now_utc()
        lease_until = moment + timedelta(seconds=lease_seconds)

        candidate = (
            select(EventDelivery.id)
            .where(
                or_(
                    (EventDelivery.status == DeliveryStatus.PENDING)
                    & (EventDelivery.next_attempt_at <= moment),
                    (EventDelivery.status == DeliveryStatus.PROCESSING)
                    & (EventDelivery.lease_expires_at < moment),
                )
            )
            .order_by(EventDelivery.received_at)
            .limit(1)
            .scalar_subquery()
        )

        result = await self._session.execute(
            update(EventDelivery)
            .where(EventDelivery.id == candidate)
            .values(
                status=DeliveryStatus.PROCESSING,
                attempts=EventDelivery.attempts + 1,
                lease_expires_at=lease_until,
            )
            .returning(EventDelivery.id)
        )
        row = result.first()
        if row is None:
            return None
        await self._session.commit()
        return await self._session.get(EventDelivery, row[0])

    async def mark_completed(
        self,
        delivery: EventDelivery,
        *,
        disposition: str,
        event_id: int | None,
        note: str | None = None,
    ) -> None:
        delivery.status = DeliveryStatus.COMPLETED
        delivery.disposition = disposition
        delivery.event_id = event_id
        delivery.note = note
        delivery.lease_expires_at = None
        delivery.last_error_code = None
        delivery.last_error_message = None

    async def mark_rejected(
        self, delivery: EventDelivery, *, disposition: str, note: str | None = None
    ) -> None:
        """Terminal, but not an error: we understood it and chose not to store it."""
        delivery.status = DeliveryStatus.REJECTED
        delivery.disposition = disposition
        delivery.note = note
        delivery.lease_expires_at = None

    async def mark_retry_or_fail(
        self,
        delivery: EventDelivery,
        *,
        error_code: str,
        error_message: str,
        max_attempts: int,
        backoff_base_seconds: float = 2.0,
    ) -> bool:
        """Schedule another attempt, or give up. Returns True if it will retry."""
        delivery.last_error_code = error_code
        delivery.last_error_message = error_message[:1000]
        delivery.lease_expires_at = None

        if delivery.attempts >= max_attempts:
            delivery.status = DeliveryStatus.FAILED
            return False

        delay = backoff_base_seconds * (2 ** (delivery.attempts - 1))
        delivery.status = DeliveryStatus.PENDING
        delivery.next_attempt_at = now_utc() + timedelta(seconds=min(delay, 300.0))
        return True

    async def get_by_uid(self, uid: str) -> EventDelivery | None:
        return await self._session.scalar(select(EventDelivery).where(EventDelivery.uid == uid))

    async def count_by_status(self) -> dict[str, int]:
        rows = await self._session.execute(
            select(EventDelivery.status, func.count()).group_by(EventDelivery.status)
        )
        return {status: count for status, count in rows}

    async def prune_raw_bodies(self, *, older_than_days: int) -> int:
        """Null out raw webhook bodies past the retention horizon.

        The delivery row itself survives permanently -- timestamps, status,
        disposition, and the link to its event are what make an ingestion
        problem diagnosable months later. Only the payload goes.
        """
        cutoff = now_utc() - timedelta(days=older_than_days)
        # Assigning None to a JSON column stores JSON 'null', not SQL NULL, so
        # IS NOT NULL would match cleared rows forever. This skips both kinds:
        # JSON null is equal, and SQL NULL compares as unknown.
        result = await self._session.execute(
            update(EventDelivery)
            .where(EventDelivery.received_at < cutoff, EventDelivery.raw_body != JSON.NULL)
            .values(raw_body=None)
        )
        return result.rowcount or 0


class EventRepository:
    """Immutable observations, their tags, and their analyses."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_by_delivery_key(self, delivery_key: str) -> Event | None:
        return await self._session.scalar(select(Event).where(Event.delivery_key == delivery_key))

    async def find_recent_by_content_hash(
        self, *, source_entity_id: str | None, content_hash: str, window_seconds: int
    ) -> Event | None:
        """Same bytes, same camera, moments ago: one occurrence delivered twice."""
        since = now_utc() - timedelta(seconds=window_seconds)
        return await self._session.scalar(
            select(Event)
            .where(
                Event.content_hash == content_hash,
                Event.source_entity_id == source_entity_id,
                Event.occurred_at >= since,
            )
            .order_by(Event.occurred_at.desc())
            .limit(1)
        )

    async def latest_content_hash(self, source_entity_id: str) -> str | None:
        """The content hash of the most recent event for this entity, unbounded.

        Deliberately not time-windowed. It answers a different question from the
        dedupe window: not "did this arrive twice just now" but "is this the very
        same frame we already have", which is how a stale image is recognised
        when the entity's own timestamp is unavailable.
        """
        return await self._session.scalar(
            select(Event.content_hash)
            .where(Event.source_entity_id == source_entity_id, Event.content_hash.is_not(None))
            .order_by(Event.occurred_at.desc())
            .limit(1)
        )

    async def latest_source_state_ts(self, source_entity_id: str) -> datetime | None:
        """The freshest image timestamp we have already consumed for this entity."""
        return await self._session.scalar(
            select(func.max(Event.source_state_ts)).where(
                Event.source_entity_id == source_entity_id
            )
        )

    async def create(self, event: Event) -> Event:
        self._session.add(event)
        await self._session.flush()
        return event

    async def add_tags(self, event_id: int, tags: list[str], *, source: str) -> None:
        existing = set(
            (
                await self._session.scalars(
                    select(EventTag.tag).where(EventTag.event_id == event_id)
                )
            ).all()
        )
        for tag in tags:
            if tag not in existing:
                self._session.add(EventTag(event_id=event_id, tag=tag, source=source))
                existing.add(tag)

    async def add_analysis(self, analysis: EventAnalysis) -> EventAnalysis:
        self._session.add(analysis)
        await self._session.flush()
        return analysis

    async def increment_duplicate_count(self, event: Event) -> None:
        event.duplicate_count += 1

    async def get_by_uid(self, uid: str) -> Event | None:
        return await self._session.scalar(select(Event).where(Event.uid == uid))

    async def analyses_for(self, event_id: int) -> list[EventAnalysis]:
        return list(
            (
                await self._session.scalars(
                    select(EventAnalysis)
                    .where(EventAnalysis.event_id == event_id)
                    .order_by(EventAnalysis.attempt)
                )
            ).all()
        )

    async def tags_for(self, event_id: int) -> list[str]:
        return sorted(
            (
                await self._session.scalars(
                    select(EventTag.tag).where(EventTag.event_id == event_id)
                )
            ).all()
        )

    async def search(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        event_type_prefix: str | None = None,
        zone_id: int | None = None,
        source_entity_id: str | None = None,
        tags: list[str] | None = None,
        person: str | None = None,
        limit: int = 50,
    ) -> list[Event]:
        """Time-range query with the filters the MCP tools expose."""
        stmt = select(Event)
        if start is not None:
            stmt = stmt.where(Event.occurred_at >= ensure_utc(start))
        if end is not None:
            stmt = stmt.where(Event.occurred_at <= ensure_utc(end))
        if event_type_prefix:
            stmt = stmt.where(Event.event_type.like(f"{event_type_prefix}%"))
        if zone_id is not None:
            stmt = stmt.where(Event.zone_id == zone_id)
        if source_entity_id:
            stmt = stmt.where(Event.source_entity_id == source_entity_id)
        if tags:
            for tag in tags:
                stmt = stmt.where(
                    Event.id.in_(select(EventTag.event_id).where(EventTag.tag == tag))
                )
        if person:
            # Kept in the payload, not a column: names are camera-specific, and
            # `events` knows nothing about cameras. A missing or null list
            # yields no rows here, so "no answer" never matches a name.
            named = func.json_each(Event.payload, "$.identified_people").table_valued("value")
            stmt = stmt.where(
                select(1)
                .select_from(named)
                .where(func.lower(named.c.value) == func.lower(person.strip()))
                .correlate(Event)
                .exists()
            )
        stmt = stmt.order_by(Event.occurred_at.desc()).limit(limit)
        return list((await self._session.scalars(stmt)).all())

    async def recent_shared(self, *, limit: int, per_source: int) -> list[Event]:
        """The newest events, with no source crowding out the others.

        Each source gets its newest ``per_source``. Only if that leaves room do
        busier sources fill it, so a home with one camera still gets ``limit``.
        """
        ranked = select(
            Event.id,
            func.row_number()
            .over(
                partition_by=func.coalesce(Event.source_entity_id, Event.event_type),
                order_by=(Event.occurred_at.desc(), Event.id.desc()),
            )
            .label("position"),
        ).subquery()
        stmt = (
            select(Event)
            .join(ranked, ranked.c.id == Event.id)
            .order_by(ranked.c.position > per_source, Event.occurred_at.desc(), Event.id.desc())
            .limit(limit)
        )
        events = (await self._session.scalars(stmt)).all()
        return sorted(events, key=lambda e: (e.occurred_at, e.id), reverse=True)


class IncidentRepository:
    """Groups of events that look like one real-world occurrence."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_open_in_zone(
        self, *, zone_id: int | None, window_seconds: int, at: datetime
    ) -> Incident | None:
        if zone_id is None:
            return None
        floor = ensure_utc(at) - timedelta(seconds=window_seconds)
        return await self._session.scalar(
            select(Incident)
            .where(
                Incident.zone_id == zone_id,
                Incident.status == "open",
                func.coalesce(Incident.ended_at, Incident.started_at) >= floor,
            )
            .order_by(Incident.started_at.desc())
            .limit(1)
        )

    async def create(self, incident: Incident) -> Incident:
        self._session.add(incident)
        await self._session.flush()
        return incident

    async def get_by_uid(self, uid: str) -> Incident | None:
        return await self._session.scalar(select(Incident).where(Incident.uid == uid))

    async def delete_all(self) -> None:
        """Incidents are derived and disposable; improving the rule means recomputing."""
        await self._session.execute(delete(Incident))


class CameraHealthRepository:
    """Current camera health, and the interval history behind it.

    The two are written together but obey different rules: the current row is
    debounced so a single dropped request does not announce an outage, while
    the interval history is eager and records every adverse observation. That
    asymmetry is the point -- debouncing history would let a real outage vanish
    from the record, which is the one thing this must never do.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ----------------------------------------------------------------- #
    # Current

    async def get(self, camera_key: str) -> CameraHealth | None:
        return await self._session.get(CameraHealth, camera_key)

    def add_current(self, row: CameraHealth) -> None:
        """Register a newly created current-health row."""
        self._session.add(row)

    async def all_current(self) -> list[CameraHealth]:
        return list(
            (
                await self._session.scalars(select(CameraHealth).order_by(CameraHealth.camera_key))
            ).all()
        )

    # ----------------------------------------------------------------- #
    # History

    async def open_interval(self, camera_key: str) -> CameraHealthInterval | None:
        """The interval still in progress for this camera, if any."""
        return await self._session.scalar(
            select(CameraHealthInterval)
            .where(
                CameraHealthInterval.camera_key == camera_key,
                CameraHealthInterval.ended_at.is_(None),
            )
            .order_by(CameraHealthInterval.started_at.desc())
            .limit(1)
        )

    async def start_interval(
        self,
        *,
        camera_key: str,
        status: str,
        reason: str | None,
        at: datetime,
    ) -> CameraHealthInterval:
        interval = CameraHealthInterval(
            camera_key=camera_key,
            status=status,
            reason=reason,
            started_at=ensure_utc(at),
            ended_at=None,
            observed_through=ensure_utc(at),
        )
        self._session.add(interval)
        await self._session.flush()
        return interval

    async def close_interval(
        self, interval: CameraHealthInterval, *, at: datetime | None = None
    ) -> None:
        """End an interval.

        ``at`` is the moment observation continued to -- pass it only when we
        were genuinely still watching, in which case the status held right up to
        the poll that saw it change. Omit it after any break in observation:
        closing at "now" then would claim we kept watching across a gap, which
        is exactly the fabricated continuity this schema exists to prevent.

        Never earlier than ``observed_through``, since that much is confirmed.
        """
        end = ensure_utc(at) if at is not None else interval.observed_through
        interval.ended_at = max(end, interval.observed_through, ensure_utc(interval.started_at))

    async def extend_interval(self, interval: CameraHealthInterval, *, at: datetime) -> None:
        """Confirm the interval's status is still current as of ``at``."""
        interval.observed_through = ensure_utc(at)

    async def intervals_for(
        self, camera_key: str, *, start: datetime, end: datetime
    ) -> list[CameraHealthInterval]:
        """Every interval overlapping [start, end], in chronological order.

        An open interval (ended_at NULL) is included whenever it began before
        the window ends; how much of it is actually *confirmed* is decided by
        the coverage algebra reading ``observed_through``, not here.
        """
        start, end = ensure_utc(start), ensure_utc(end)
        return list(
            (
                await self._session.scalars(
                    select(CameraHealthInterval)
                    .where(
                        CameraHealthInterval.camera_key == camera_key,
                        CameraHealthInterval.started_at <= end,
                        or_(
                            CameraHealthInterval.ended_at.is_(None),
                            CameraHealthInterval.ended_at >= start,
                        ),
                    )
                    .order_by(CameraHealthInterval.started_at)
                )
            ).all()
        )

    async def first_observed_at(self, camera_key: str) -> datetime | None:
        """This camera's observation boundary; None if never monitored."""
        return await self._session.scalar(
            select(func.min(CameraHealthInterval.started_at)).where(
                CameraHealthInterval.camera_key == camera_key
            )
        )


class DeliveryGapRepository:
    """Triggers Home Assistant fired that never reached us, and how far we looked."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def deliveries_between(
        self, *, camera_key: str, start: datetime, end: datetime
    ) -> list[EventDelivery]:
        """Deliveries received for one camera in a window.

        Matches against *deliveries*, not persisted events, and deliberately:
        a delivery that arrived and was rejected as a stale image did reach us.
        That is an ingest outcome, not a transport loss, and counting it as a
        delivery gap would blame the network for a camera timing problem.
        """
        rows = await self._session.scalars(
            select(EventDelivery).where(
                EventDelivery.received_at >= ensure_utc(start),
                EventDelivery.received_at <= ensure_utc(end),
            )
        )
        return [
            d
            for d in rows.all()
            if isinstance(d.raw_body, dict) and d.raw_body.get("camera") == camera_key
        ]

    async def record_gap(
        self,
        *,
        camera_key: str,
        trigger_entity: str,
        ha_trigger_at: datetime,
        ha_image_ts: datetime | None,
        detected_at: datetime,
    ) -> CameraDeliveryGap | None:
        """Record one missing delivery. Idempotent on (camera, trigger instant).

        Re-examining a window is normal -- the lookback deliberately overlaps --
        so the same trigger is seen many times. Keying on Home Assistant's own
        transition timestamp means a repeat pass recognises it rather than
        filing a duplicate.
        """
        moment = ensure_utc(ha_trigger_at)
        existing = await self._session.scalar(
            select(CameraDeliveryGap).where(
                CameraDeliveryGap.camera_key == camera_key,
                CameraDeliveryGap.ha_trigger_at == moment,
            )
        )
        if existing is not None:
            return None

        gap = CameraDeliveryGap(
            camera_key=camera_key,
            trigger_entity=trigger_entity,
            ha_trigger_at=moment,
            ha_image_ts=ensure_utc(ha_image_ts) if ha_image_ts else None,
            detected_at=ensure_utc(detected_at),
            status="missing",
            reason=DeliveryGapReason.WEBHOOK_NOT_RECEIVED,
        )
        self._session.add(gap)
        await self._session.flush()
        return gap

    async def resolve_gap(
        self, *, camera_key: str, ha_trigger_at: datetime, delivery_id: int | None
    ) -> bool:
        """Mark a previously-missing trigger as delivered after all.

        A delivery can arrive late -- retried transport, a queue draining after
        a network partition. The gap was still real when recorded, so the row
        is kept and re-labelled rather than deleted.
        """
        gap = await self._session.scalar(
            select(CameraDeliveryGap).where(
                CameraDeliveryGap.camera_key == camera_key,
                CameraDeliveryGap.ha_trigger_at == ensure_utc(ha_trigger_at),
                CameraDeliveryGap.status == "missing",
            )
        )
        if gap is None:
            return False
        gap.status = "matched"
        gap.matched_delivery_id = delivery_id
        return True

    async def gaps_between(
        self, *, start: datetime, end: datetime, camera_key: str | None = None
    ) -> list[CameraDeliveryGap]:
        stmt = select(CameraDeliveryGap).where(
            CameraDeliveryGap.ha_trigger_at >= ensure_utc(start),
            CameraDeliveryGap.ha_trigger_at <= ensure_utc(end),
            CameraDeliveryGap.status == "missing",
        )
        if camera_key is not None:
            stmt = stmt.where(CameraDeliveryGap.camera_key == camera_key)
        rows = await self._session.scalars(stmt.order_by(CameraDeliveryGap.ha_trigger_at))
        return list(rows.all())

    # ----------------------------------------------------------------- #

    async def get_state(self, camera_key: str) -> CameraPipelineState | None:
        return await self._session.get(CameraPipelineState, camera_key)

    async def all_states(self) -> list[CameraPipelineState]:
        rows = await self._session.scalars(
            select(CameraPipelineState).order_by(CameraPipelineState.camera_key)
        )
        return list(rows.all())

    async def mark_checked(
        self,
        *,
        camera_key: str,
        checked_at: datetime,
        checked_from: datetime,
        checked_through: datetime,
        last_verified_delivery_at: datetime | None,
    ) -> None:
        """Advance the reconciliation watermark for one camera.

        ``checked_from`` is the earliest instant the pass actually examined, and
        it becomes the boundary on first run. It is not the same as
        ``checked_through``: a pass reads Home Assistant's recorder over a whole
        lookback window, so the first pass legitimately verifies the preceding
        hour rather than only the instant it ran. Using the watermark for both
        would report an hour we genuinely checked as unknown.
        """
        state = await self.get_state(camera_key)
        if state is None:
            state = CameraPipelineState(
                camera_key=camera_key,
                last_checked_at=ensure_utc(checked_at),
                checked_through=ensure_utc(checked_through),
                first_checked_at=ensure_utc(checked_from),
                last_verified_delivery_at=None,
            )
            self._session.add(state)
        else:
            state.last_checked_at = ensure_utc(checked_at)
            state.checked_through = max(state.checked_through, ensure_utc(checked_through))
        if last_verified_delivery_at is not None:
            current = state.last_verified_delivery_at
            moment = ensure_utc(last_verified_delivery_at)
            if current is None or moment > current:
                state.last_verified_delivery_at = moment


class SensorRepository:
    """Stored sensor readings and how far each measurement has been synced."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def sync_state(self, sensor_key: str, measurement: str) -> SensorSyncState | None:
        return await self._session.get(SensorSyncState, (sensor_key, measurement))

    async def all_sync_states(self) -> list[SensorSyncState]:
        return list((await self._session.scalars(select(SensorSyncState))).all())

    def add_sync_state(self, row: SensorSyncState) -> None:
        self._session.add(row)

    async def last_state(self, sensor_key: str, measurement: str) -> SensorState | None:
        return await self._session.scalar(
            select(SensorState)
            .where(SensorState.sensor_key == sensor_key, SensorState.measurement == measurement)
            .order_by(SensorState.started_at.desc())
            .limit(1)
        )

    def add_state(self, row: SensorState) -> None:
        self._session.add(row)

    async def states_between(
        self, sensor_key: str, measurement: str, *, start: datetime, end: datetime
    ) -> list[Row[tuple[datetime, float | None, str, str | None]]]:
        """(started_at, value, status, unit) rows that apply in [start, end], oldest first.

        Columns rather than entities: a year of one energy measurement is tens
        of thousands of rows, and none of them is going to be modified.

        Includes the last row before ``start``: in a step function that row is
        what held at ``start``, and leaving it out would turn the opening of
        every window into a gap.
        """
        start, end = ensure_utc(start), ensure_utc(end)
        base = select(
            SensorState.started_at, SensorState.value, SensorState.status, SensorState.unit
        ).where(SensorState.sensor_key == sensor_key, SensorState.measurement == measurement)
        carry_in = (
            await self._session.execute(
                base.where(SensorState.started_at <= start)
                .order_by(SensorState.started_at.desc())
                .limit(1)
            )
        ).first()
        inside = (
            await self._session.execute(
                base.where(SensorState.started_at > start, SensorState.started_at <= end).order_by(
                    SensorState.started_at
                )
            )
        ).all()
        return ([carry_in] if carry_in is not None else []) + list(inside)

    async def first_known_at(self, sensor_key: str, measurement: str) -> datetime | None:
        """When this measurement's record begins: its earliest row HA actually had."""
        return await self._session.scalar(
            select(func.min(SensorState.started_at)).where(
                SensorState.sensor_key == sensor_key,
                SensorState.measurement == measurement,
                SensorState.status != "no_record",
            )
        )

    async def prune(self, *, older_than_days: int) -> int:
        cutoff = now_utc() - timedelta(days=older_than_days)
        result = await self._session.execute(
            delete(SensorState).where(SensorState.started_at < cutoff)
        )
        return int(result.rowcount or 0)


class ThermostatRepository:
    """The audit trail of requests to set a thermostat."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, row: ThermostatChange) -> None:
        self._session.add(row)

    async def recent(self, sensor_key: str, *, limit: int = 5) -> list[ThermostatChange]:
        return list(
            (
                await self._session.scalars(
                    select(ThermostatChange)
                    .where(ThermostatChange.sensor_key == sensor_key)
                    .order_by(ThermostatChange.requested_at.desc())
                    .limit(limit)
                )
            ).all()
        )


#: Width of a history bucket. Every timezone's midnight falls on a quarter
#: hour, so buckets this size fold exactly into local days.
BUCKET_SECONDS = 900


class DashboardRepository:
    """Aggregates over everything stored, for the admin dashboard. Read-only."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def table_bytes(self) -> dict[str, int] | None:
        """Bytes per table, its indexes included. None if SQLite cannot say.

        ``dbstat`` is a compile-time option, absent from some SQLite builds.
        """
        try:
            rows = await self._session.execute(
                text(
                    "SELECT COALESCE(m.tbl_name, s.name), SUM(s.pgsize) "
                    "FROM dbstat s LEFT JOIN sqlite_master m ON m.name = s.name "
                    "GROUP BY 1"
                )
            )
        except OperationalError:
            return None
        return {name: int(size) for name, size in rows}

    async def table_stats(
        self, model: Any, moment: Any | None, *, since: datetime
    ) -> dict[str, Any]:
        """Row count, and when ``moment`` is given its extent and recent additions."""
        if moment is None:
            rows = await self._session.scalar(select(func.count()).select_from(model))
            return {"rows": rows or 0, "oldest": None, "newest": None, "recent": None}
        count, oldest, newest, recent = (
            await self._session.execute(
                select(
                    func.count(),
                    func.min(moment),
                    func.max(moment),
                    func.count().filter(moment >= ensure_utc(since)),
                ).select_from(model)
            )
        ).one()
        return {"rows": count, "oldest": oldest, "newest": newest, "recent": recent}

    async def delivery_buckets(self, *, start: datetime) -> list[tuple[int, str | None, int]]:
        """(bucket start as a Unix time, disposition, count) since ``start``."""
        bucket = cast(func.strftime("%s", EventDelivery.received_at), Integer).op("/")(
            BUCKET_SECONDS
        )
        rows = await self._session.execute(
            select(bucket, EventDelivery.disposition, func.count())
            .where(EventDelivery.received_at >= ensure_utc(start))
            .group_by(bucket, EventDelivery.disposition)
        )
        return [(int(b) * BUCKET_SECONDS, disposition, n) for b, disposition, n in rows]

    async def first_delivery_at(self) -> datetime | None:
        return await self._session.scalar(select(func.min(EventDelivery.received_at)))

    async def camera_outcomes(self, *, since: datetime) -> list[tuple[str, str | None, int]]:
        """(camera, disposition, count) of deliveries since ``since``.

        The camera is only in the raw body, so this cannot see past the raw
        retention window. A cleared body is JSON ``null``, not SQL NULL;
        json_extract gives NULL for both, and neither names a camera.
        """
        camera = func.json_extract(EventDelivery.raw_body, "$.camera")
        rows = await self._session.execute(
            select(camera, EventDelivery.disposition, func.count())
            .where(EventDelivery.received_at >= ensure_utc(since), camera.is_not(None))
            .group_by(camera, EventDelivery.disposition)
        )
        return [(str(c), disposition, n) for c, disposition, n in rows]

    async def latest_camera_outcomes(
        self, *, since: datetime, limit: int
    ) -> list[tuple[str, str | None, int]]:
        """As ``camera_outcomes``, but only each camera's newest ``limit`` finished ones."""
        camera = func.json_extract(EventDelivery.raw_body, "$.camera")
        newest = (
            select(
                camera.label("camera"),
                EventDelivery.disposition,
                func.row_number()
                .over(
                    partition_by=camera,
                    order_by=(EventDelivery.received_at.desc(), EventDelivery.id.desc()),
                )
                .label("position"),
            )
            .where(
                EventDelivery.received_at >= ensure_utc(since),
                EventDelivery.disposition.is_not(None),
                camera.is_not(None),
            )
            .subquery()
        )
        rows = await self._session.execute(
            select(newest.c.camera, newest.c.disposition, func.count())
            .where(newest.c.position <= limit)
            .group_by(newest.c.camera, newest.c.disposition)
        )
        return [(str(c), disposition, n) for c, disposition, n in rows]

    async def last_confirmed_images(self) -> dict[str, datetime]:
        """Per source entity, the newest picture whose own time was known."""
        rows = await self._session.execute(
            select(Event.source_entity_id, func.max(Event.source_state_ts))
            .where(Event.source_entity_id.is_not(None), Event.source_state_ts.is_not(None))
            .group_by(Event.source_entity_id)
        )
        return dict(rows.tuples().all())

    async def image_times(
        self, *, since: datetime
    ) -> list[tuple[str | None, datetime, datetime | None]]:
        """(source entity, event time, picture time) of events since ``since``."""
        rows = await self._session.execute(
            select(Event.source_entity_id, Event.occurred_at, Event.source_state_ts).where(
                Event.occurred_at >= ensure_utc(since)
            )
        )
        return list(rows.tuples().all())

    async def events_by_type(self, *, start: datetime) -> dict[str, int]:
        rows = await self._session.execute(
            select(Event.event_type, func.count())
            .where(Event.occurred_at >= ensure_utc(start))
            .group_by(Event.event_type)
            .order_by(func.count().desc())
        )
        return dict(rows.tuples().all())

    async def top_tags(self, *, start: datetime, limit: int) -> dict[str, int]:
        rows = await self._session.execute(
            select(EventTag.tag, func.count())
            .join(Event, Event.id == EventTag.event_id)
            .where(Event.occurred_at >= ensure_utc(start))
            .group_by(EventTag.tag)
            .order_by(func.count().desc(), EventTag.tag)
            .limit(limit)
        )
        return dict(rows.tuples().all())

    async def oldest_unfinished(self) -> datetime | None:
        return await self._session.scalar(
            select(func.min(EventDelivery.received_at)).where(
                EventDelivery.status.in_([DeliveryStatus.PENDING, DeliveryStatus.PROCESSING])
            )
        )

    async def failed_deliveries(self, *, since: datetime) -> tuple[int, datetime | None]:
        count, first = (
            await self._session.execute(
                select(func.count(), func.min(EventDelivery.received_at)).where(
                    EventDelivery.status == DeliveryStatus.FAILED,
                    EventDelivery.received_at >= ensure_utc(since),
                )
            )
        ).one()
        return count, first

    async def failed_analyses(self, *, since: datetime) -> tuple[int, datetime | None]:
        """Events left without a description: a retry that worked is not a failure."""
        succeeded = select(EventAnalysis.event_id).where(EventAnalysis.status == "ok")
        count, first = (
            await self._session.execute(
                select(
                    func.count(func.distinct(EventAnalysis.event_id)),
                    func.min(EventAnalysis.started_at),
                ).where(
                    EventAnalysis.status == "failed",
                    EventAnalysis.started_at >= ensure_utc(since),
                    EventAnalysis.event_id.not_in(succeeded),
                )
            )
        ).one()
        return count, first
