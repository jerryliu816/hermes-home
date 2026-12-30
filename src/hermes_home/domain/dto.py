"""What leaves this service.

These shapes are an external contract: Hermes' prompts and config depend on the
tool names and the field names here, so renaming one means touching another
system. Two rules follow from that.

**Only ``uid`` is ever exposed.** Database row ids stay internal, so we remain
free to renumber, re-import, or re-derive without breaking a caller.

**Unknown is an explicit ``null``, never an omitted key.** A language model
reading a result will infer "zero" from an absent field. Keeping the key present
with a null value is what preserves the distinction all the way to the reader.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class AnalysisView(BaseModel):
    """One vision attempt, as reported outward."""

    model_config = ConfigDict(extra="forbid")

    status: str = Field(description="ok | failed | refused | skipped")
    provider: str
    model: str | None
    prompt_version: str
    attempt: int
    observation: dict[str, Any] | None = Field(
        description="Structured scene observation; null when the analysis did not succeed."
    )
    error_code: str | None = None
    latency_ms: int | None = None


class EventView(BaseModel):
    """One observation, as reported outward."""

    model_config = ConfigDict(extra="forbid")

    uid: str
    event_type: str = Field(description='Dotted namespace, e.g. "camera.person_detected".')
    source: str
    source_entity_id: str | None
    camera: str | None = Field(description="Camera key from cameras.yaml, when known.")
    zone: str | None = Field(description="Zone key where the event occurred.")
    zone_name: str | None

    occurred_at: datetime = Field(description="When it happened, UTC.")
    occurred_at_local: str = Field(description="Same instant in the configured display timezone.")
    received_at: datetime

    tags: list[str] = Field(default_factory=list)
    identified_people: list[str] | None = Field(
        default=None,
        description=(
            "Names the camera's own recognition reported, e.g. Eufy's. Not from the "
            "vision model, and can be wrong. [] = nobody was named (NOT proof of a "
            "stranger); null = no answer available."
        ),
    )
    identity_source: str | None = Field(
        default=None, description="Home Assistant entity that reported the names."
    )
    summary: str | None = Field(
        default=None, description="One-line scene summary from the latest successful analysis."
    )
    analysis: AnalysisView | None = Field(
        default=None, description="Latest analysis attempt; null if never analyzed."
    )
    duplicate_count: int = Field(
        description="How many additional deliveries were suppressed as this same event."
    )
    incident_uid: str | None = None


class EventBrief(BaseModel):
    """One observation as it appears in a list: what a reader needs to answer.

    List tools return many events at once, and the full ``EventView`` is mostly
    pipeline detail (entity ids, receive time, prompt version, latency) plus a
    scene summary repeated inside the observation. Measured on a real day: 20
    full events came to 37 KB, enough to push a 64K-context agent into spilling
    the result to disk and reading it back in pieces. The brief keeps the facts
    and drops the plumbing; ``home_get_event`` still returns everything.

    The counts keep the explicit-null rule: ``person_count: null`` is unknown,
    not zero, so the keys are always present.
    """

    model_config = ConfigDict(extra="forbid")

    uid: str
    event_type: str
    camera: str | None
    zone: str | None
    occurred_at: datetime
    occurred_at_local: str
    tags: list[str] = Field(default_factory=list)
    identified_people: list[str] | None = Field(
        description=(
            "Names the camera's own recognition reported, e.g. Eufy's. Not from the "
            "vision model, and can be wrong. [] = nobody was named (NOT proof of a "
            "stranger); null = no answer available."
        ),
    )
    summary: str | None
    person_count: int | None
    vehicle_count: int | None
    animal_count: int | None
    package_present: bool | None
    analysis_status: str | None = Field(
        description="ok | failed | refused | skipped; null if never analyzed."
    )
    analyzed_by: str | None = Field(description='"provider/model" of the latest analysis.')
    duplicate_count: int
    incident_uid: str | None

    @classmethod
    def of(cls, view: EventView) -> EventBrief:
        analysis = view.analysis
        observation = (analysis.observation if analysis else None) or {}
        analyzed_by = None
        if analysis:
            analyzed_by = (
                f"{analysis.provider}/{analysis.model}" if analysis.model else analysis.provider
            )
        return cls(
            uid=view.uid,
            event_type=view.event_type,
            camera=view.camera,
            zone=view.zone,
            occurred_at=view.occurred_at,
            occurred_at_local=view.occurred_at_local,
            tags=view.tags,
            identified_people=view.identified_people,
            summary=view.summary,
            person_count=observation.get("person_count"),
            vehicle_count=observation.get("vehicle_count"),
            animal_count=observation.get("animal_count"),
            package_present=observation.get("package_present"),
            analysis_status=analysis.status if analysis else None,
            analyzed_by=analyzed_by,
            duplicate_count=view.duplicate_count,
            incident_uid=view.incident_uid,
        )


class ZoneView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    name: str
    kind: str
    adjacent_to: list[str] = Field(default_factory=list)
    relations: list[dict[str, str]] = Field(default_factory=list)
    observed_by_cameras: list[str] = Field(default_factory=list)
    sensors: list[str] = Field(
        default_factory=list,
        description="Sensors located here (thermometers etc.). See home_list_sensors.",
    )


class CameraView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    name: str
    aliases: list[str] = Field(
        default_factory=list,
        description="Other names for this camera, e.g. an older name still used in speech.",
    )
    located_in: str
    observes: list[str] = Field(default_factory=list)
    partial_coverage: list[str] = Field(
        default_factory=list,
        description="Zones this camera sees only part of.",
    )
    current_health: str | None = Field(
        default=None,
        description=(
            "Effective health right now: healthy | degraded | offline | unknown. "
            "Distinct from the fields above, which describe where the camera points "
            "regardless of whether it is working."
        ),
    )
    health_checked_at: datetime | None = Field(
        default=None, description="When health was last confirmed. Null if never monitored."
    )


class CameraHealthView(BaseModel):
    """One camera's current health, as reported outward.

    ``status`` is the *effective* status, computed at read time. A persisted
    "healthy" row is only as good as its ``checked_at``: if the monitor stopped,
    crashed or was disabled, that row would otherwise keep asserting health
    forever. So staleness is evaluated when the question is asked, not when the
    answer was written -- a dead monitor cannot mask itself by failing to write.
    ``persisted_status`` keeps the raw value visible so the difference is
    inspectable rather than merely asserted.
    """

    model_config = ConfigDict(extra="forbid")

    key: str
    name: str
    aliases: list[str] = Field(default_factory=list)
    located_in: str
    observes: list[str] = Field(default_factory=list)
    partial_coverage: list[str] = Field(default_factory=list)

    status: str = Field(description="healthy | degraded | offline | unknown (effective).")
    reason: str | None = Field(default=None, description="Structured reason code, or null.")
    persisted_status: str | None = Field(
        default=None,
        description="What the monitor last wrote, before staleness was applied.",
    )
    checked_at: datetime | None = Field(default=None, description="Last completed health poll.")
    last_healthy_at: datetime | None = None
    offline_since: datetime | None = None
    camera_state: str | None = Field(default=None, description="Raw Home Assistant entity state.")
    image_state: str | None = None
    last_image_update_at: datetime | None = None
    last_event_at: datetime | None = Field(
        default=None,
        description=(
            "When this camera last produced a stored event. NOT a health signal: a "
            "camera with no events for days may be perfectly healthy in a quiet week."
        ),
    )
    monitored: bool = Field(
        default=True, description="False when health monitoring is disabled for the service."
    )


class CoverageSpan(BaseModel):
    """One stretch of time that was not covered, or not verifiable."""

    model_config = ConfigDict(extra="forbid")

    start: datetime
    end: datetime
    status: str
    reason: str | None = None
    meaning: str | None = Field(
        default=None,
        description=(
            "Plain-language meaning of `reason`. A monitoring gap means WE stopped "
            "observing, not that the camera failed -- do not report it as an outage."
        ),
    )
    camera: str | None = None
    events_observed: int = Field(
        default=0,
        description=(
            "Events actually recorded inside this unverified span. Any number above "
            "zero is positive proof the camera and pipeline worked at those instants, "
            "so never say 'nothing was recorded' about this period. It does NOT shorten "
            "or resolve the span: the rest of it remains unobserved."
        ),
    )


class PipelineGapView(BaseModel):
    """One Home Assistant trigger that never reached hermes-home."""

    model_config = ConfigDict(extra="forbid")

    camera: str
    ha_trigger_timestamp: datetime
    reason: str
    meaning: str | None = None


class PipelineCoverageView(BaseModel):
    """Whether hermes-home was known to be receiving what Home Assistant sent.

    A wholly separate failure from camera health, and one that camera health
    cannot see: a camera can be healthy while every one of its events is lost
    in transit. When `complete` is false, the stored event history is known to
    be incomplete -- an empty result then means events are MISSING, not that
    nothing happened.
    """

    model_config = ConfigDict(extra="forbid")

    start: datetime
    end: datetime
    complete: bool | None = Field(
        description=(
            "true = reconciliation was running and every Home Assistant trigger had a "
            "matching delivery (a quiet period counts as true); false = deliveries are "
            "known missing; null = reconciliation was not running, so nothing can be "
            "claimed either way."
        )
    )
    reason: str | None = None
    meaning: str | None = None
    cameras_considered: list[str] = Field(default_factory=list)
    delivery_gaps: list[PipelineGapView] = Field(default_factory=list)
    unknown_periods: list[CoverageSpan] = Field(default_factory=list)


class CameraPipelineHealthView(BaseModel):
    """Current delivery-path health for one camera."""

    model_config = ConfigDict(extra="forbid")

    status: str = Field(description="healthy | degraded | unknown")
    verification_mode: str = Field(
        description=(
            "active = a trigger was recently confirmed delivered end to end; "
            "no_recent_trigger = reconciliation is running and finding nothing wrong, "
            "but nothing has fired lately to exercise the path (a quiet camera, which "
            "is normal and NOT a fault); passive = reconciliation is not running."
        )
    )
    reason: str | None = None
    last_verified_delivery_at: datetime | None = None
    last_reconciliation_check_at: datetime | None = None
    open_gap_count: int = 0


class CoverageView(BaseModel):
    """Whether cameras were actually working over a period.

    Entirely distinct from field of view. This says whether the equipment was
    operating; ``field_of_view`` says where it points. A zone can be fully
    covered operationally and still only partly visible, and merging the two
    into one number is how a partly-watched zone becomes an all-clear.
    """

    model_config = ConfigDict(extra="forbid")

    start: datetime
    end: datetime
    complete: bool | None = Field(
        description=(
            "true = confirmed covered; false = a known gap exists; null = cannot be "
            "determined. Null is NOT 'fine' -- it means nobody was recording health "
            "then, so no claim either way is available."
        )
    )
    reason: str | None = None
    cameras_considered: list[str] = Field(default_factory=list)
    coverage_gaps: list[CoverageSpan] = Field(default_factory=list)
    unknown_periods: list[CoverageSpan] = Field(default_factory=list)
    field_of_view: dict[str, Any] | None = Field(
        default=None,
        description="Static coverage of the zone: which cameras point at it, and how fully.",
    )


class SensorView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    name: str
    aliases: list[str] = Field(default_factory=list)
    located_in: str
    measurements: list[str]


class HomeView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    timezone: str
    zones: list[ZoneView]
    cameras: list[CameraView]
    sensors: list[SensorView] = Field(
        default_factory=list,
        description=(
            "Thermometers and other sensors, and where they are. Readings: "
            "home_list_sensors (now) and home_sensor_history (past)."
        ),
    )
    unobserved_zones: list[str] = Field(
        description="Zones no camera watches. Absence of events there means nothing."
    )
    partially_observed_zones: list[str] = Field(
        default_factory=list,
        description=(
            "Zones only partly covered. An absence of events is weaker evidence here "
            "than in a fully covered zone -- say so rather than reporting an all-clear."
        ),
    )


class ActivitySummary(BaseModel):
    """A deterministic tally. No prose, no inference, no model call.

    Natural-language synthesis is Hermes' job; this hands it counts and a
    timeline to reason over.
    """

    model_config = ConfigDict(extra="forbid")

    start: datetime
    end: datetime
    timezone: str
    event_count: int
    by_type: dict[str, int]
    by_zone: dict[str, int]
    by_camera: dict[str, int]
    by_tag: dict[str, int]
    by_identified_person: dict[str, int] = Field(
        description=(
            "Events per person named by a camera's own recognition. Counts only the "
            "times someone was recognised, so it is a minimum, not a full record."
        )
    )
    incident_count: int
    timeline: list[EventBrief]
    note: str | None = None
