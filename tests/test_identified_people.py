"""Names reported by a camera's own recognition: read, stored, searched.

The line being held: hermes-home records a camera system's claim, labelled as
one. The vision model still never sees or produces a name.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from hermes_home.api.deps import AppState
from hermes_home.clients.home_assistant import HomeAssistantClient
from hermes_home.config import CameraConfig, validate_cameras_against_settings
from hermes_home.core.errors import ConfigError, HomeAssistantError
from hermes_home.core.time import now_utc
from hermes_home.ingest import identity
from hermes_home.mcp.server import create_mcp_server
from hermes_home.storage.engine import session_scope
from hermes_home.storage.models import Event, EventAnalysis
from hermes_home.vision.mock import MockVisionProvider
from tests.conftest import OTHER_IMAGE, FakeHomeAssistant
from tests.test_ingest_pipeline import _enqueue, _run_worker_once

ENTITY = "sensor.front_door_person_name"
#: Old enough that the lookup has nothing to wait for.
T0 = now_utc() - timedelta(minutes=2)


class NamingHA(FakeHomeAssistant):
    """Adds recorder history, starting with the state in force, as HA does."""

    def __init__(self, *changes: tuple[float, str], base: datetime = T0) -> None:
        super().__init__(image_state_ts=base + timedelta(seconds=4))
        self.changes = [(base + timedelta(seconds=s), v) for s, v in changes]
        self.history_calls: list[str] = []
        self.history_error: Exception | None = None

    async def get_state_history(self, entity_id, *, start, end=None):
        self.history_calls.append(entity_id)
        if self.history_error:
            raise self.history_error
        before = [v for t, v in self.changes if t <= start]
        inside = [(t, v) for t, v in self.changes if start < t <= end]
        return ([(start, before[-1])] if before else []) + inside


@pytest.fixture
def cameras(cameras_config):
    cameras_config.cameras["front_door"].person_name_entity = ENTITY
    return cameras_config


def camera(**extra) -> CameraConfig:
    return CameraConfig(
        name="Door", event_image_entity="image.d", location="x", person_name_entity=ENTITY, **extra
    )


async def names(ha, cam=None, at=T0):
    return await identity.fetch_identified_people(ha, cam or camera(), occurred_at=at)


# --- reading ---------------------------------------------------------------- #


async def test_name_is_read_even_after_the_sensor_has_cleared() -> None:
    ha = NamingHA((-60, "No Person"), (0.2, "Unknown Person"), (4.6, "Jerry"), (14, "No Person"))
    assert await names(ha) == ["Jerry"]


async def test_several_people_are_all_kept_once() -> None:
    ha = NamingHA((0, "Jerry"), (1, "Alice"), (2, "Jerry"))
    assert await names(ha) == ["Jerry", "Alice"]


async def test_nobody_named_is_an_empty_list() -> None:
    assert await names(NamingHA((0, "Unknown Person"), (9, "unavailable"))) == []


async def test_name_left_over_from_an_earlier_detection_is_not_used() -> None:
    assert await names(NamingHA((-8, "Alice"), (2, "No Person"))) == []


async def test_name_after_the_window_belongs_to_a_later_event() -> None:
    assert await names(NamingHA((11, "Alice"))) == []


async def test_no_configured_entity_means_no_lookup() -> None:
    ha = NamingHA((0, "Jerry"))
    cam = CameraConfig(name="Door", event_image_entity="image.d", location="x")
    assert await names(ha, cam) is None
    assert ha.history_calls == []


async def test_a_failed_lookup_is_unknown_not_empty() -> None:
    ha = NamingHA()
    ha.history_error = HomeAssistantError("ha_timeout", "x", retryable=True)
    assert await names(ha) is None


async def test_a_fresh_event_waits_for_the_name_and_never_longer(monkeypatch) -> None:
    waits: list[float] = []

    async def fake_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(identity.asyncio, "sleep", fake_sleep)
    await names(NamingHA(), at=now_utc())
    await names(NamingHA(), at=now_utc() + timedelta(hours=1))  # a skewed clock
    assert 15 < waits[0] <= 16
    assert waits[1] == 16


async def test_name_can_come_from_an_event_entity_attribute() -> None:
    """The same person twice in a row is two entries, and one may predate us."""

    def entry(seconds: float, name: str | None) -> dict:
        at = (T0 + timedelta(seconds=seconds)).isoformat()
        return {"state": at, "last_updated": at, "attributes": {"person_name": name}}

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[[entry(-30, "Jerry"), entry(1, "Jerry"), entry(2, None)]])

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = HomeAssistantClient("http://ha.test", "t", client=http)
    assert await names(client, camera(person_name_attribute="person_name")) == ["Jerry"]
    await http.aclose()


# --- config ----------------------------------------------------------------- #


def test_attribute_without_an_entity_is_refused() -> None:
    with pytest.raises(ValueError, match="person_name_entity"):
        CameraConfig(
            name="D", event_image_entity="image.d", location="x", person_name_attribute="n"
        )


def test_the_name_wait_must_fit_inside_the_lease(settings, cameras) -> None:
    budget = settings.analysis_budget_seconds_for(cameras)
    cameras.cameras["front_door"].person_name_entity = None
    assert budget - settings.analysis_budget_seconds_for(cameras) == 16
    cameras.cameras["front_door"].person_name_entity = ENTITY
    settings.ingest_lease_seconds = int(budget)
    with pytest.raises(ConfigError, match="person-name wait"):
        validate_cameras_against_settings(settings, cameras)


# --- storing and searching --------------------------------------------------- #


class RecordingVision(MockVisionProvider):
    def __init__(self) -> None:
        super().__init__()
        self.requests: list = []

    async def analyze(self, request):
        self.requests.append(request)
        return await super().analyze(request)


async def test_name_is_stored_on_the_event_and_kept_from_the_model(
    session_factory, settings, cameras
) -> None:
    vision = RecordingVision()
    await _enqueue(session_factory, occurred_at=T0)
    await _run_worker_once(session_factory, settings, cameras, NamingHA((1, "Zebedee")), vision)

    async with session_scope(session_factory) as session:
        event = await session.scalar(select(Event))
        analysis = await session.scalar(select(EventAnalysis))
        assert event.payload["identified_people"] == ["Zebedee"]
        assert event.payload["identity_source"] == ENTITY
        assert "Zebedee" not in str(analysis.observation)
    assert vision.requests and "Zebedee" not in str(vision.requests[0].context)


async def test_a_failed_lookup_does_not_cost_the_event(session_factory, settings, cameras) -> None:
    ha = NamingHA()
    ha.history_error = HomeAssistantError("ha_not_found", "x")
    await _enqueue(session_factory, occurred_at=T0)
    await _run_worker_once(session_factory, settings, cameras, ha)
    async with session_scope(session_factory) as session:
        assert (await session.scalar(select(Event))).payload["identified_people"] is None


async def test_search_by_name(session_factory, settings, home_config, cameras) -> None:
    later = T0 + timedelta(seconds=60)
    await _enqueue(session_factory, occurred_at=T0)
    await _run_worker_once(session_factory, settings, cameras, NamingHA((1, "Jerry"), (2, "Alice")))
    second = NamingHA((1, "Unknown Person"), base=later)
    second.image = OTHER_IMAGE
    await _enqueue(session_factory, occurred_at=later)
    await _run_worker_once(session_factory, settings, cameras, second)
    async with session_scope(session_factory) as session:
        # An event from before names existed has no key at all.
        old = await session.scalar(select(Event).order_by(Event.occurred_at))
        session.add(
            Event(
                uid="old",
                delivery_key="old",
                event_type="camera.motion",
                source="home_assistant",
                source_entity_id=old.source_entity_id,
                zone_id=old.zone_id,
                occurred_at=T0 - timedelta(hours=1),
                received_at=T0,
                payload={"camera": "front_door"},
                created_at=T0,
            )
        )

    state = AppState(
        settings=settings,
        engine=None,
        session_factory=session_factory,
        home=home_config,
        cameras=cameras,
        ha_client=None,
        vision=None,
    )
    mcp = create_mcp_server(state)

    async def call(tool, **arguments):
        result = await mcp.call_tool(tool, arguments)
        assert not result.is_error, result.content
        return result.structured_content

    everything = (await call("home_search_events"))["events"]
    assert [e["identified_people"] for e in everything] == [[], ["Jerry", "Alice"], None]

    found = await call("home_search_events", person=" alice ")
    assert [e["identified_people"] for e in found["events"]] == [["Jerry", "Alice"]]
    full = await call("home_get_event", uid=found["events"][0]["uid"])
    assert full["event"]["identity_source"] == ENTITY

    missing = await call("home_search_events", person="Ali")
    assert missing["count"] == 0
    assert "does not show they were absent" in missing["hint"]

    summary = await call(
        "home_summarize_activity",
        start_time=(T0 - timedelta(hours=2)).isoformat(),
        end_time=now_utc().isoformat(),
    )
    assert summary["by_identified_person"] == {"Jerry": 1, "Alice": 1}
