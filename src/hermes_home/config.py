"""Configuration.

Two sources, deliberately separated:

* **Environment / ``.env``** -- secrets and deployment settings. Never committed.
* **``config/*.yaml``** -- the non-secret description of the home: zones, their
  relationships, and which camera watches what.

Both are validated at startup, and failures are loud: a service that silently
starts with no webhook secret is worse than one that refuses to start.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from hermes_home.core.errors import ConfigError

#: Where the house description lives, relative to the working directory.
#:
#: Deliberately cwd-relative rather than derived from this file's location: once
#: the package is pip-installed, a path built from ``__file__`` points inside
#: site-packages, which is both wrong and confusing. The working directory is
#: the repo root in development and /app in the container, so both resolve
#: correctly, and CONFIG_DIR overrides it anywhere else.
DEFAULT_CONFIG_DIR = Path("config")

#: Alembic config, resolved the same cwd-relative way and for the same reason.
DEFAULT_ALEMBIC_INI = Path("alembic.ini")


#: How long after an event a camera's reported person name still belongs to it.
#: Measured on Eufy over ten days: 103 names, all within 8s of a trigger.
IDENTITY_WINDOW_SECONDS = 10.0

#: Extra time for Home Assistant's recorder to commit (every 5s by default).
IDENTITY_SETTLE_SECONDS = 6.0

#: Shortest accepted DASHBOARD_PASSWORD.
MIN_DASHBOARD_PASSWORD = 12


class Settings(BaseSettings):
    """Environment-driven settings. Secrets live here and nowhere else."""

    # hide_input_in_errors: a validation error must name the bad setting without
    # echoing its value, which may be a token or a URL with credentials in it.
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    # Home Assistant. The URL is entirely env-driven so a changed HA address
    # never requires a source change.
    home_assistant_url: str = "http://homeassistant.local"
    home_assistant_token: str = ""
    home_assistant_timeout_seconds: float = 10.0

    # Webhook
    webhook_secret: str = ""
    webhook_max_body_bytes: int = 65536

    # Vision. One provider for every camera, chosen here and nowhere else.
    # There is deliberately no fallback: an outage of the selected provider is
    # recorded as a failed analysis, never quietly answered by a different one.
    vision_provider: Literal["mock", "anthropic", "ollama", "omlx"] = "mock"
    vision_model: str = "claude-sonnet-5"
    anthropic_api_key: str = ""
    #: Total deadline for ONE analysis attempt, end to end. For Ollama that
    #: includes waiting behind other requests, a cold model load, and generation.
    vision_timeout_seconds: float = Field(default=30.0, gt=0, le=600)
    vision_retain_images: bool = False

    # Ollama (only read when VISION_PROVIDER=ollama). The native API, not the
    # OpenAI-compatible /v1 one: the native endpoint takes a JSON schema in
    # ``format`` and reports completion status we can verify.
    #: Native API base. http://127.0.0.1:11434 when run natively, and
    #: http://host.docker.internal:11434 from inside the container. No /v1.
    ollama_base_url: str = "http://127.0.0.1:11434"
    #: Context for the camera request only. One frame plus the prompt fits in a
    #: few thousand tokens; this does not touch any other Ollama client's context.
    ollama_num_ctx: int = Field(default=8192, ge=2048, le=32768)
    ollama_num_predict: int = Field(default=2048, ge=256, le=8192)
    #: Whether to send ``think``. "omit" sends nothing, which is the only safe
    #: choice for a model without the thinking capability (Ollama rejects the
    #: flag there). "false" is recommended for a thinking-capable model: this is
    #: perception on one frame, and reasoning tokens only add latency.
    ollama_think: Literal["omit", "true", "false"] = "omit"
    #: Per-request keep_alive, e.g. "30m". Unset leaves Ollama's own default.
    #: Never changes Ollama's global configuration.
    ollama_keep_alive: str | None = None

    # oMLX (only read when VISION_PROVIDER=omlx). Its OpenAI-compatible server
    # has no Ollama API, so it needs its own provider, not just another URL.
    #: Server origin without /v1. From inside the container use
    #: http://host.docker.internal:<port>.
    omlx_base_url: str = "http://127.0.0.1:8000"
    omlx_max_tokens: int = Field(default=2048, ge=256, le=8192)
    #: Sent as the chat template's ``enable_thinking``; "omit" sends nothing.
    omlx_think: Literal["omit", "true", "false"] = "false"
    #: Only needed when oMLX does not allow unauthenticated inference.
    omlx_api_key: str = ""

    # Ingest worker
    ingest_worker_concurrency: int = Field(default=1, ge=1, le=16)
    ingest_max_attempts: int = Field(default=5, ge=1, le=20)
    ingest_lease_seconds: int = Field(default=120, ge=10)
    ingest_poll_seconds: float = 1.0
    dedupe_window_seconds: int = Field(default=15, ge=0)
    correlation_window_seconds: int = Field(default=120, ge=0)
    #: How long an incident stays open after its last event. Matches the
    #: correlation window by default: an incident should remain open exactly as
    #: long as it could still legitimately attract another correlated event.
    incident_idle_seconds: int = Field(default=120, ge=0)
    #: How often the maintenance loop looks for incidents to close.
    incident_sweep_interval_seconds: int = Field(default=60, ge=1)

    # Camera health monitoring. Answers "was this camera actually working then?",
    # which is a different question from "does a camera point there" and must
    # never be confused with it.
    camera_health_enabled: bool = True
    camera_health_interval_seconds: int = Field(default=60, ge=5, le=3600)
    #: Consecutive adverse polls before the *current* status changes. History is
    #: never debounced -- see health/monitor.py for why those differ.
    camera_health_failure_threshold: int = Field(default=2, ge=1, le=10)

    # Delivery reconciliation. Camera health says the camera was working; this
    # says Home Assistant's events actually reached us. They are different
    # failures with different causes, and one has already happened here without
    # the other: on 2026-09-09 four triggers fired while the cameras were
    # healthy and every one of the deliveries was lost in transit.
    delivery_reconciliation_enabled: bool = True
    delivery_reconciliation_interval_seconds: int = Field(default=300, ge=30, le=3600)
    #: How far back each pass re-examines. Must exceed the interval so a pass
    #: that is skipped or slow does not leave an unexamined hole.
    delivery_reconciliation_lookback_seconds: int = Field(default=3600, ge=300)
    #: How long a trigger is given to become a delivery before it counts as
    #: missing. Deliveries are matched on ``received_at``, which is committed
    #: when the webhook arrives, so this covers transit from Home Assistant --
    #: not freshness or vision time, which happen after receipt.
    delivery_settle_seconds: int = Field(default=90, ge=30, le=600)
    #: Half-width of the window in which a delivery is considered to belong to
    #: a trigger. The automation posts within milliseconds; this is slack for
    #: clock skew between Home Assistant and here.
    delivery_match_window_seconds: int = Field(default=30, ge=5, le=300)

    @property
    def camera_health_gap_tolerance_seconds(self) -> float:
        """How long a silence proves we stopped watching rather than merely idled.

        A poll may only extend an interval's ``observed_through`` within this
        window. Beyond it the interval is split and the silence becomes an
        explicit monitoring gap, because a camera being healthy before and after
        an outage says nothing whatsoever about the middle.
        """
        return self.camera_health_interval_seconds * 2

    @property
    def camera_health_stale_after_seconds(self) -> float:
        """When a persisted current-health row stops being believable.

        Evaluated at read time, so a monitor that has died cannot keep asserting
        health simply by no longer writing.
        """
        return max(self.camera_health_interval_seconds * 3, 180)

    # Sensor readings (thermometers and the like, from config/sensors.yaml).
    # Pulled from Home Assistant's recorder rather than pushed, so an outage of
    # this service shorter than HA's own retention loses nothing.
    sensor_sync_enabled: bool = True
    sensor_sync_interval_seconds: int = Field(default=60, ge=15, le=3600)
    #: How far back a never-synced measurement is filled from HA's recorder.
    #: HA keeps 10 days by default; asking for more just finds nothing older.
    sensor_backfill_days: int = Field(default=10, ge=0, le=60)
    sensor_retention_days: int = Field(default=365, ge=1)

    @property
    def sensor_stale_after_seconds(self) -> float:
        """When a sensor's synced record stops being believable as current."""
        return max(self.sensor_sync_interval_seconds * 3, 180)

    # Freshness gate. Measured on real Eufy hardware: the event still lands on
    # the image entity ~3.7s after the detection trigger fires, so the budget
    # (attempts x interval) must comfortably exceed that. 15s by default.
    # Waiting is free here -- the webhook was acknowledged long ago.
    freshness_poll_attempts: int = Field(default=15, ge=1, le=120)
    freshness_poll_interval_seconds: float = Field(default=1.0, gt=0, le=10)
    #: How far before the trigger an event still may be stamped and still count
    #: as belonging to it. Both timestamps come from Home Assistant's own clock,
    #: so this only absorbs integrations that stamp at capture, not at receipt.
    freshness_tolerance_seconds: float = Field(default=5.0, ge=0, le=120)

    # Retention
    delivery_raw_retention_days: int = Field(default=14, ge=1)
    retention_sweep_interval_seconds: int = 3600

    # Service. Loopback by default -- this watches a private home, so exposure
    # should be a deliberate act, not a default.
    host: str = "127.0.0.1"
    port: int = 8099
    database_url: str = "sqlite+aiosqlite:///./data/hermes-home.db"
    log_level: str = "INFO"
    log_format: Literal["console", "json"] = "console"
    display_timezone: str = "UTC"

    #: How long shutdown waits for an in-flight delivery before cancelling it.
    #: Must be comfortably under the container stop grace period, or Docker
    #: SIGKILLs us mid-job. A job is freshness-wait + vision, so ~30s is typical.
    shutdown_grace_seconds: float = Field(default=30.0, ge=0, le=300)

    #: Extra Host header values the MCP endpoint will accept, comma separated.
    #: DNS-rebinding protection stays ON; this widens the allowlist rather than
    #: disabling it. localhost and 127.0.0.1 (the path Hermes uses, running on
    #: the same machine) are always included. Add a LAN address here only if an
    #: MCP client connects across the network.
    mcp_allowed_hosts: str = ""

    #: Password for the admin dashboard at /dashboard (user name "admin").
    #: Empty means the dashboard does not exist: every route answers 404.
    dashboard_password: str = ""

    home_name: str = "Home"
    config_dir: Path = DEFAULT_CONFIG_DIR
    alembic_ini: Path = DEFAULT_ALEMBIC_INI

    @field_validator("home_assistant_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("ollama_base_url", "omlx_base_url")
    @classmethod
    def _validate_local_base_url(cls, value: str, info: ValidationInfo) -> str:
        """A bare server origin: no credentials, query, fragment or API path.

        Errors name the problem but never echo the value, which could carry a
        credential someone pasted into it.
        """
        name = (info.field_name or "").upper()
        value = value.strip().rstrip("/")
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"{name} must be an http(s) URL with a host")
        if parts.username or parts.password:
            raise ValueError(f"{name} must not contain credentials")
        if parts.query or parts.fragment:
            raise ValueError(f"{name} must not contain a query or fragment")
        if parts.path.rstrip("/").endswith(("/v1", "/api")):
            raise ValueError(
                f"{name} is the server address without /v1 or /api, "
                "e.g. http://host.docker.internal:<port>"
            )
        return value

    @field_validator("ollama_keep_alive")
    @classmethod
    def _validate_keep_alive(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        value = value.strip()
        # Ollama's duration syntax; a negative or unbounded value would pin the
        # model in memory forever, which should be a deliberate global choice.
        if not re.fullmatch(r"\d{1,4}(s|m|h)", value):
            raise ValueError("OLLAMA_KEEP_ALIVE must look like 300s, 30m or 2h")
        return value

    @property
    def analysis_budget_seconds(self) -> float:
        """Worst-case time one delivery can legitimately hold its lease.

        Freshness wait, two bounded analysis attempts with the pipeline's retry
        delay between them, and a margin for persistence. The lease must exceed
        this, or a slow but healthy job is reclaimed and processed twice.
        """
        freshness = self.freshness_poll_attempts * self.freshness_poll_interval_seconds
        return freshness + 2 * self.vision_timeout_seconds + 2.0 + 15.0

    def freshness_attempts_for(self, camera: CameraConfig) -> int:
        """Poll attempts for one camera: its own wait when it sets one, else the global."""
        if camera.freshness_wait_seconds is None:
            return self.freshness_poll_attempts
        return math.ceil(camera.freshness_wait_seconds / self.freshness_poll_interval_seconds)

    def analysis_budget_seconds_for(self, cameras: CamerasConfig) -> float:
        """:attr:`analysis_budget_seconds`, with the slowest camera's freshness wait
        and, when any camera reports names, the wait for one."""
        attempts = max(
            (self.freshness_attempts_for(c) for c in cameras.cameras.values()),
            default=self.freshness_poll_attempts,
        )
        freshness = attempts * self.freshness_poll_interval_seconds
        identity = (
            IDENTITY_WINDOW_SECONDS + IDENTITY_SETTLE_SECONDS
            if any(c.person_name_entity for c in cameras.cameras.values())
            else 0.0
        )
        return freshness + 2 * self.vision_timeout_seconds + 2.0 + 15.0 + identity

    def mcp_host_allowlist(self) -> list[str]:
        """Host values the MCP endpoint accepts, with and without the port."""
        names = ["localhost", "127.0.0.1"]
        names += [h.strip() for h in self.mcp_allowed_hosts.split(",") if h.strip()]
        allowed: list[str] = []
        for name in names:
            host = name.split(":", 1)[0]
            for candidate in (host, f"{host}:{self.port}", name):
                if candidate not in allowed:
                    allowed.append(candidate)
        return allowed

    def require_for_runtime(self) -> None:
        """Fail fast on configuration that is required to actually serve traffic.

        Not called by the test suite, which supplies its own settings.
        """
        missing: list[str] = []
        if not self.webhook_secret:
            missing.append("WEBHOOK_SECRET")
        if not self.home_assistant_token:
            missing.append("HOME_ASSISTANT_TOKEN")
        if self.vision_provider == "anthropic" and not self.anthropic_api_key:
            missing.append("ANTHROPIC_API_KEY (required when VISION_PROVIDER=anthropic)")
        if missing:
            raise ConfigError(
                "missing required configuration: " + ", ".join(missing) + ". See .env.example."
            )
        self.validate_local_selection()

    def validate_dashboard_password(self) -> None:
        """Refuse a password too weak for a page the whole LAN can reach.

        A plain check rather than a pydantic validator: a pydantic error quotes
        the rejected input, which would print the password into the log.
        """
        if self.dashboard_password and len(self.dashboard_password) < MIN_DASHBOARD_PASSWORD:
            raise ConfigError(
                f"DASHBOARD_PASSWORD must be at least {MIN_DASHBOARD_PASSWORD} characters "
                "(leave it empty to turn the dashboard off)"
            )

    def validate_local_selection(self) -> None:
        """Checks that make choosing a local model (Ollama or oMLX) a deliberate, workable act.

        Called from :meth:`require_for_runtime` and again when the provider is
        built. The second call matters: the container starts uvicorn's app
        factory directly, which never passes through the CLI's runtime check.
        """
        if self.vision_provider not in ("ollama", "omlx"):
            return
        if self.vision_model.startswith("claude-"):
            # The default model name is Anthropic's. Selecting a local runner without
            # choosing a local model would send a request bound to fail on every
            # event; make the choice explicit instead.
            raise ConfigError(
                f"VISION_PROVIDER={self.vision_provider} needs VISION_MODEL set to an "
                "installed local vision model (e.g. gemma4:31b), not a Claude model name"
            )
        # Enforced for local models only, where long timeouts are expected. Applying it
        # to an existing Anthropic deployment could refuse to start a service
        # that runs fine today, and that path is not changing here.
        if self.ingest_lease_seconds <= self.analysis_budget_seconds:
            raise ConfigError(
                f"INGEST_LEASE_SECONDS={self.ingest_lease_seconds} does not exceed the "
                f"worst-case job time of {self.analysis_budget_seconds:.0f}s (freshness "
                "budget + 2 x VISION_TIMEOUT_SECONDS + retry delay + margin); a slow job "
                "would be reclaimed and processed twice. Raise the lease or lower the timeout."
            )


# --------------------------------------------------------------------------- #
# Home description (non-secret YAML)
# --------------------------------------------------------------------------- #


class ZoneConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    kind: Literal["interior", "exterior", "threshold", "structure"] = "exterior"
    parent: str | None = None
    # Optional geometry: normalized coordinates, polygons, orientation. Absent in
    # v1; present in the model so a house map needs no schema change later.
    attributes: dict[str, Any] = Field(default_factory=dict)


class ZoneRelation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_zone: str = Field(alias="from")
    to_zone: str = Field(alias="to")
    relation: Literal["adjacent", "leads_to", "overlooks"] = "adjacent"
    bidirectional: bool = True


class HomeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = "Home"
    zones: dict[str, ZoneConfig] = Field(default_factory=dict)
    relationships: list[ZoneRelation] = Field(default_factory=list)


class CameraConfig(BaseModel):
    """How to obtain one camera's event still, and where it looks.

    The key this config is filed under is a **permanent identifier**. Once health
    history exists, it is the join key in ``camera_health`` and
    ``camera_health_intervals``, so renaming it orphans that camera's entire
    recorded history while presenting the new key as never-monitored. ``name``
    and ``aliases`` exist so the words people use can change without touching it.

    ``event_image_strategy`` is the seam that keeps vendor differences out of the
    pipeline. Eufy exposes an ``image.*`` entity whose state advances on each new
    event, which gives us a freshness signal; other cameras may not. Swapping
    strategy is a config change, not a code change.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    #: Other names a person might use for this camera. Home Assistant entity IDs
    #: outlive the names people actually use -- `camera.driveway` is mounted on
    #: the garage and is called Garage Left -- so this lets a question phrased
    #: the old way still resolve. Purely descriptive; nothing routes on it.
    aliases: list[str] = Field(default_factory=list)
    camera_entity: str | None = None
    event_image_entity: str | None = None
    #: The Home Assistant entity whose transition to "on" fires this camera's
    #: automation -- the authoritative signal that a webhook should have been
    #: delivered. Required for delivery reconciliation; without it a camera is
    #: simply not reconciled.
    #:
    #: Stated explicitly rather than inferred from a naming convention, because
    #: it is genuinely not uniform: this house's front door triggers on
    #: `binary_sensor.front_door_person_detected` while every other camera uses
    #: `*_motion_detected`. Guessing would silently reconcile the wrong entity.
    #:
    #: Deliberately NOT the event-image entity. Measured on real hardware: an
    #: `image.*` entity advances for reasons other than detections (a refresh at
    #: 09:03:39 with no motion, no person, and no automation run), so keying on
    #: it would invent delivery gaps that never happened.
    trigger_entity: str | None = None
    #: Entity the health monitor watches, when the camera entity is a poor proxy
    #: for whether the device is actually reachable. Defaults to camera_entity.
    health_entity: str | None = None
    #: States of ``health_entity`` that mean healthy, e.g. ``["on"]`` for a
    #: connectivity binary_sensor.
    #:
    #: Availability and state are independent signals. A connectivity sensor
    #: reports disconnection through its *state* while remaining perfectly
    #: available, so availability-only rules would call a disconnected camera
    #: healthy -- the precise false all-clear this whole feature exists to
    #: prevent. Leave empty for availability-only semantics (the default, and
    #: what every camera used before this existed).
    #:
    #: Comparison is exact after strip() and casefold(). There is deliberately
    #: no truthiness table: the config says which states mean healthy for this
    #: entity, and the monitor does not guess.
    health_healthy_states: list[str] = Field(default_factory=list)
    event_image_strategy: Literal["image_entity_state", "camera_snapshot", "none"] = (
        "image_entity_state"
    )
    #: How long to wait for this camera's event still, overriding the global
    #: FRESHNESS_POLL_ATTEMPTS x FRESHNESS_POLL_INTERVAL_SECONDS.
    #:
    #: Cameras do not all publish at the same speed. Measured on 2026-11-01:
    #: the gecko camera's image advanced 60-62s after every one of 23 motion
    #: triggers, so the global 15s wait rejected nearly all of them as stale --
    #: correct frames, discarded for arriving late. Raising the global wait
    #: instead would let any camera whose image never advances hold the single
    #: worker that long. The lease must still cover the slowest camera; that
    #: is checked at startup.
    freshness_wait_seconds: float | None = Field(default=None, gt=0, le=600)
    location: str
    observes: list[str] = Field(default_factory=list)
    #: Zones this camera sees only part of. Coverage is otherwise treated as
    #: binary, and "the backyard is covered" over-claims when the camera sees
    #: only the half nearest the house -- the same mistake as calling an
    #: unwatched zone quiet, one level subtler. Must name zones the camera
    #: actually covers (its location, or something it observes).
    partial_coverage: list[str] = Field(default_factory=list)
    #: Extra instruction appended to the base vision prompt for this camera only.
    #:
    #: Some cameras are not watching for intruders. One here points inside a
    #: reptile enclosure, where "an animal is present" is the normal state rather
    #: than something to escalate, and the useful description is behavioral. The
    #: base prompt cannot know that, and hardcoding a camera key in the prompt
    #: layer would make every future exception a code change.
    #:
    #: It steers emphasis -- what scene_summary, activity, notable_attributes and
    #: tags should dwell on. It cannot relax the rules that make an observation
    #: trustworthy: null handling, confidence, the tag vocabulary, and the ban on
    #: guessing are re-asserted after it (see vision/prompts.py), so a context
    #: that tries to loosen them loses.
    vision_context: str | None = None
    #: Where this camera's own system reports the name of a person it recognised,
    #: e.g. ``sensor.front_door_person_name``. Setting it makes hermes-home store
    #: names, so it is off unless stated. Leave it out and no name is ever read.
    person_name_entity: str | None = None
    #: Read the name from this attribute instead of the entity's state, for
    #: integrations that report detections on an ``event.*`` entity.
    person_name_attribute: str | None = None
    #: Values that mean "nobody named", compared ignoring case.
    person_name_ignore: list[str] = Field(default_factory=lambda: ["No Person", "Unknown Person"])

    @field_validator("event_image_strategy")
    @classmethod
    def _strategy_has_entity(cls, value: str, info: Any) -> str:
        return value

    def model_post_init(self, _context: Any) -> None:
        if self.event_image_strategy == "image_entity_state" and not self.event_image_entity:
            raise ValueError(
                f"camera {self.name!r} uses strategy 'image_entity_state' "
                "but has no event_image_entity"
            )
        if self.event_image_strategy == "camera_snapshot" and not self.camera_entity:
            raise ValueError(
                f"camera {self.name!r} uses strategy 'camera_snapshot' but has no camera_entity"
            )
        if self.person_name_attribute and not self.person_name_entity:
            raise ValueError(
                f"camera {self.name!r} sets person_name_attribute without person_name_entity"
            )
        if self.health_healthy_states and not self.health_entity:
            # Otherwise the predicate would silently change how camera_entity is
            # judged, which is not what anyone writing this line intends.
            raise ValueError(
                f"camera {self.name!r} sets health_healthy_states without health_entity; "
                "name the entity whose states those are"
            )

    def health_check_entity(self) -> str | None:
        """The entity whose availability (and possibly state) means 'reachable'."""
        return self.health_entity or self.camera_entity

    def reconcilable(self) -> bool:
        """Whether this camera's deliveries can be checked against HA history."""
        return bool(self.trigger_entity and self.event_image_entity)


class CamerasConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cameras: dict[str, CameraConfig] = Field(default_factory=dict)


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"missing configuration file: {path} (copy the .example alongside it)")
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a YAML mapping at the top level")
    return data


def load_home_config(config_dir: Path) -> HomeConfig:
    raw = _load_yaml(config_dir / "home.yaml")
    return HomeConfig.model_validate(raw.get("home", raw))


def load_cameras_config(config_dir: Path) -> CamerasConfig:
    return CamerasConfig.model_validate(_load_yaml(config_dir / "cameras.yaml"))


def validate_home_and_cameras(home: HomeConfig, cameras: CamerasConfig) -> None:
    """Cross-check the two files. A camera pointing at a zone that does not exist
    is a typo we should catch at startup, not at 3am on a real event."""
    known = set(home.zones)
    problems: list[str] = []
    for key, camera in cameras.cameras.items():
        if camera.location not in known:
            problems.append(f"camera {key!r} location {camera.location!r} is not a declared zone")
        for observed in camera.observes:
            if observed not in known:
                problems.append(f"camera {key!r} observes unknown zone {observed!r}")
        covered = {camera.location, *camera.observes}
        for partial in camera.partial_coverage:
            if partial not in known:
                problems.append(f"camera {key!r} partial_coverage names unknown zone {partial!r}")
            elif partial not in covered:
                problems.append(
                    f"camera {key!r} lists {partial!r} as partial coverage but does not "
                    "cover it at all"
                )
    for rel in home.relationships:
        for endpoint in (rel.from_zone, rel.to_zone):
            if endpoint not in known:
                problems.append(f"relationship references unknown zone {endpoint!r}")
    if problems:
        raise ConfigError("invalid home configuration:\n  - " + "\n  - ".join(problems))


def validate_cameras_against_settings(settings: Settings, cameras: CamerasConfig) -> None:
    """Per-camera waits (freshness, person name) must still fit inside the ingest lease.

    Only enforced when some camera sets one, so a deployment that sets none
    behaves exactly as before.
    """
    slow = {
        k: c
        for k, c in cameras.cameras.items()
        if c.freshness_wait_seconds is not None or c.person_name_entity
    }
    if not slow:
        return
    budget = settings.analysis_budget_seconds_for(cameras)
    if settings.ingest_lease_seconds <= budget:
        longest = max(slow, key=lambda k: settings.freshness_attempts_for(slow[k]))
        raise ConfigError(
            f"INGEST_LEASE_SECONDS={settings.ingest_lease_seconds} does not exceed the "
            f"worst-case job time of {budget:.0f}s for camera {longest!r} (its "
            "freshness wait + 2 x VISION_TIMEOUT_SECONDS + retry delay + margin, plus "
            "the person-name wait if any camera sets person_name_entity); a slow job would "
            "be reclaimed and processed twice. Raise the lease or shorten the wait."
        )


# --------------------------------------------------------------------------- #
# Sensors (non-secret YAML, optional)
# --------------------------------------------------------------------------- #

#: Sensor keys and measurement names. Lowercase slugs, because both are join
#: keys in the database and appear verbatim in MCP results.
_SLUG = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class Bounds(BaseModel):
    """An acceptable band. Either side may be open."""

    model_config = ConfigDict(extra="forbid")

    min: float | None = None
    max: float | None = None

    def model_post_init(self, _context: Any) -> None:
        if self.min is None and self.max is None:
            raise ValueError("a range needs at least one of min or max")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError(f"range min {self.min} is above max {self.max}")


class NightBounds(Bounds):
    """A band that replaces the daytime range between two local clock times.

    Many targets legitimately differ at night -- a reptile enclosure is meant to
    cool off -- and a single range would report that as a fault every evening.
    ``from`` may be later than ``to``; the window then crosses midnight.
    """

    from_time: str = Field(alias="from")
    to_time: str = Field(alias="to")

    def model_post_init(self, _context: Any) -> None:
        super().model_post_init(_context)
        for value in (self.from_time, self.to_time):
            if not _CLOCK.match(value):
                raise ValueError(f"night times must be HH:MM (24h), got {value!r}")
        if self.from_time == self.to_time:
            raise ValueError("night 'from' and 'to' must differ")


def _yaml_word(value: Any) -> Any:
    """Undo YAML 1.1 reading a bare ``off`` / ``on`` as a boolean."""
    if value is False:
        return "off"
    if value is True:
        return "on"
    return value


class MeasurementConfig(BaseModel):
    """One quantity a sensor reports, backed by one Home Assistant entity."""

    model_config = ConfigDict(extra="forbid")

    entity: str
    #: The unit ranges are written in and results are reported in. Omit to use
    #: whatever Home Assistant reports. Temperatures in another unit are
    #: converted; any other mismatch is treated as unknown rather than compared.
    unit: str | None = None
    range: Bounds | None = None
    night: NightBounds | None = None
    #: Read this attribute of ``entity`` instead of its state -- a thermostat's
    #: setpoint (``temperature``) or what it is doing (``hvac_action``).
    attribute: str | None = None
    #: Text states as numbers, e.g. ``{heating: 1, idle: 0}``: the time-weighted
    #: mean is then the share of time spent heating. A state not listed here is
    #: stored as unknown, never as 0.
    states: dict[str, float] | None = None
    #: Store at most one value per clock-aligned interval this long. For a
    #: sensor that reports every few seconds: a power reading becomes its
    #: average over the interval, a ``total`` its value at the interval's start.
    #: Omit to keep every change. Divides an hour, so intervals meet the clock.
    every_minutes: Literal[5, 10, 15, 30, 60] | None = None
    #: A cumulative meter (lifetime kWh). What matters is how far it advanced,
    #: so it is answered by difference and never averaged.
    total: bool = False

    @field_validator("states", mode="before")
    @classmethod
    def _yaml_off(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return {_yaml_word(k): v for k, v in value.items()}
        return value

    def model_post_init(self, _context: Any) -> None:
        if "." not in self.entity:
            raise ValueError(f"entity {self.entity!r} is not a Home Assistant entity id")
        if self.night is not None and self.range is None:
            raise ValueError("a night range overrides a daytime range; set range as well")
        if self.attribute is not None and self.unit is None and self.states is None:
            # HA gives a unit for an entity's state, never for an attribute.
            raise ValueError(
                f"attribute {self.attribute!r} has no unit in Home Assistant; set unit "
                "(or states, for a text attribute)"
            )
        if self.states is not None and not self.states:
            raise ValueError("states, when given, must map at least one state")
        if self.states is not None and self.every_minutes is not None:
            raise ValueError("every_minutes would average text states; leave it out")
        if self.total and (self.states is not None or self.range is not None):
            raise ValueError("a total is a cumulative meter; it takes no states or range")

    @property
    def source(self) -> str:
        """The entity, or ``entity[attribute]``: what this measurement reads."""
        return f"{self.entity}[{self.attribute}]" if self.attribute else self.entity


class SetpointLimits(BaseModel):
    """The setpoints Hermes may choose, both inclusive."""

    model_config = ConfigDict(extra="forbid")

    min: float
    max: float

    def model_post_init(self, _context: Any) -> None:
        if self.min > self.max:
            raise ValueError(f"setpoint min {self.min} is above max {self.max}")


#: Modes Home Assistant's climate domain defines.
CLIMATE_MODES = ("off", "heat", "cool", "heat_cool", "auto", "dry", "fan_only")


class ThermostatConfig(BaseModel):
    """Makes a sensor settable: which ``climate.*`` entity, and within what.

    These limits are the house's, and sit inside the device's own. A request
    outside them is refused before Home Assistant is called.
    """

    model_config = ConfigDict(extra="forbid")

    entity: str
    setpoint: SetpointLimits
    #: Modes Hermes may switch to. Omit ``off`` to stop it turning the heat off.
    modes: list[str] = Field(default_factory=lambda: ["heat", "cool", "heat_cool", "off"])
    #: Unit the limits are written in, and the device's unit.
    unit: str = "°F"

    @field_validator("modes", mode="before")
    @classmethod
    def _yaml_off(cls, value: Any) -> Any:
        if isinstance(value, list):
            return [_yaml_word(v) for v in value]
        return value

    def model_post_init(self, _context: Any) -> None:
        if not self.entity.startswith("climate."):
            raise ValueError(f"thermostat entity {self.entity!r} must be a climate.* entity")
        for mode in self.modes:
            if mode not in CLIMATE_MODES:
                raise ValueError(
                    f"thermostat mode {mode!r} is not one of {', '.join(CLIMATE_MODES)}"
                )


#: The flows of a home energy system. Each direction has its own name, so no
#: reader ever has to know which sign means charging or exporting.
ENERGY_FLOWS = (
    "solar",
    "home",
    "grid_import",
    "grid_export",
    "battery_charge",
    "battery_discharge",
)


class EnergyForecastConfig(BaseModel):
    """Expected solar production, as measurement names of the same sensor.

    Each is a list because a forecast integration makes one set of entities per
    roof plane. The planes are summed, and one unknown plane makes the sum
    unknown rather than quietly smaller.
    """

    model_config = ConfigDict(extra="forbid")

    today: list[str] = Field(default_factory=list)
    remaining_today: list[str] = Field(default_factory=list)
    tomorrow: list[str] = Field(default_factory=list)


class EnergyConfig(BaseModel):
    """Makes a sensor an energy system: which measurement plays which part.

    Values are measurement names, stated rather than inferred from entity IDs:
    integrations offer near-duplicates (gross and net, signed and split), and a
    wrong guess would be a plausible, wrong number.
    """

    model_config = ConfigDict(extra="forbid")

    #: flow -> cumulative kWh measurement (``total: true``).
    totals: dict[str, str]
    #: flow -> power measurement.
    power: dict[str, str] = Field(default_factory=dict)
    battery_level: str | None = None
    #: 1 while connected to the grid, 0 while not.
    grid_connected: str | None = None
    forecast: EnergyForecastConfig = Field(default_factory=EnergyForecastConfig)
    #: label -> entity, read live by home_energy_status and never stored.
    live: dict[str, str] = Field(default_factory=dict)

    def model_post_init(self, _context: Any) -> None:
        if not self.totals:
            raise ValueError("energy needs at least one entry in totals")
        for group in (self.totals, self.power):
            for flow in group:
                if flow not in ENERGY_FLOWS:
                    raise ValueError(
                        f"energy flow {flow!r} is not one of {', '.join(ENERGY_FLOWS)}"
                    )
        for label, entity in self.live.items():
            if not _SLUG.match(label) or "." not in entity:
                raise ValueError(f"live entry {label!r}: {entity!r} must be slug: entity id")

    def roles(self) -> list[tuple[str, str]]:
        """Every (role, measurement name) this block refers to."""
        found = [(f"totals.{flow}", name) for flow, name in self.totals.items()]
        found += [(f"power.{flow}", name) for flow, name in self.power.items()]
        for role in ("battery_level", "grid_connected"):
            name = getattr(self, role)
            if name is not None:
                found.append((role, name))
        for role in ("today", "remaining_today", "tomorrow"):
            found += [(f"forecast.{role}", name) for name in getattr(self.forecast, role)]
        return found


class SensorConfig(BaseModel):
    """One physical device and where it is.

    The key it is filed under is a **permanent identifier**: it is the join key
    for every stored reading, exactly like a camera key. Rename with ``name`` or
    ``aliases``. Nothing here is specific to a brand -- any Home Assistant entity
    whose state is a number can be a measurement.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    aliases: list[str] = Field(default_factory=list)
    location: str
    measurements: dict[str, MeasurementConfig]
    #: Present only for a thermostat Hermes may set.
    thermostat: ThermostatConfig | None = None
    #: Present only for an energy system (solar, battery, grid).
    energy: EnergyConfig | None = None

    @property
    def kind(self) -> str:
        if self.thermostat is not None:
            return "thermostat"
        return "energy" if self.energy is not None else "sensor"

    def model_post_init(self, _context: Any) -> None:
        if not self.measurements:
            raise ValueError(f"sensor {self.name!r} has no measurements")
        for name in self.measurements:
            if not _SLUG.match(name):
                raise ValueError(
                    f"measurement name {name!r} must be a lowercase slug, e.g. 'temperature'"
                )
        if self.thermostat is not None and self.energy is not None:
            raise ValueError(f"sensor {self.name!r} cannot be both a thermostat and energy")
        self._check_energy_roles()

    def _check_energy_roles(self) -> None:
        roles = self.energy.roles() if self.energy is not None else []
        for role, name in roles:
            measurement = self.measurements.get(name)
            if measurement is None:
                raise ValueError(f"energy {role} names unknown measurement {name!r}")
            if measurement.total != role.startswith("totals."):
                raise ValueError(
                    f"energy {role}: measurement {name!r} must "
                    + ("not have" if measurement.total else "have")
                    + " total: true"
                )
        used = {name for role, name in roles if role.startswith("totals.")}
        for name, measurement in self.measurements.items():
            if measurement.total and name not in used:
                raise ValueError(
                    f"measurement {name!r} has total: true but no entry in energy.totals, "
                    "so nothing could report it"
                )


class SensorsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sensors: dict[str, SensorConfig] = Field(default_factory=dict)

    def measurement_entities(self) -> list[tuple[str, str, MeasurementConfig]]:
        """Every (sensor_key, measurement, config), in a stable order."""
        return [
            (key, name, measurement)
            for key, sensor in sorted(self.sensors.items())
            for name, measurement in sorted(sensor.measurements.items())
        ]

    def thermostats(self) -> dict[str, SensorConfig]:
        """Sensors that can be set, by key."""
        return {k: s for k, s in sorted(self.sensors.items()) if s.thermostat is not None}

    def energy_systems(self) -> dict[str, SensorConfig]:
        """Sensors that are energy systems, by key."""
        return {k: s for k, s in sorted(self.sensors.items()) if s.energy is not None}


def load_sensors_config(config_dir: Path) -> SensorsConfig:
    """``config/sensors.yaml``, or no sensors at all when the file is absent.

    Unlike cameras, sensors are optional: a house without any is a valid
    deployment, and must not be refused at startup.
    """
    path = config_dir / "sensors.yaml"
    if not path.exists():
        return SensorsConfig()
    raw = _load_yaml(path)
    if raw.get("sensors") is None:
        return SensorsConfig()
    return SensorsConfig.model_validate(raw)


def validate_sensors(home: HomeConfig, sensors: SensorsConfig, cameras: CamerasConfig) -> None:
    """Cross-check sensors against the zones and against each other."""
    known = set(home.zones)
    problems: list[str] = []
    seen: dict[str, str] = {}
    for key, sensor in sensors.sensors.items():
        if not _SLUG.match(key):
            problems.append(f"sensor key {key!r} must be a lowercase slug")
        if key in cameras.cameras:
            problems.append(f"sensor key {key!r} is also a camera key; use a distinct key")
        if sensor.location not in known:
            problems.append(f"sensor {key!r} location {sensor.location!r} is not a declared zone")
        for name, measurement in sensor.measurements.items():
            where = f"{key}.{name}"
            if measurement.source in seen:
                problems.append(
                    f"entity {measurement.source!r} is configured twice "
                    f"({seen[measurement.source]} and {where})"
                )
            seen[measurement.source] = where
    if problems:
        raise ConfigError("invalid sensor configuration:\n  - " + "\n  - ".join(problems))
