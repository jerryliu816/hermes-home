"""Names a camera system reports for the people it recognised.

hermes-home does no recognition of its own. Some camera systems do, and publish
the name through Home Assistant; this reads that claim so it can be stored
*as a claim*, beside the event and apart from the vision observation. The
vision model is never told the name and its schema still has nowhere to put one.

The recorder's history is read rather than the entity's current state, because
the name is brief: measured on Eufy, it appears 0-8s after the trigger and is
cleared about 10s later, often before the image has been analyzed.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import structlog

from hermes_home.clients.home_assistant import HomeAssistantClient
from hermes_home.config import IDENTITY_SETTLE_SECONDS, IDENTITY_WINDOW_SECONDS, CameraConfig
from hermes_home.core.errors import HomeAssistantError
from hermes_home.core.time import ensure_utc, now_utc

logger = structlog.get_logger(__name__)

#: The webhook's timestamp is taken when the automation runs, slightly after the
#: detection, so a name can be recorded just before it.
_LEAD_SECONDS = 3.0

_NO_VALUE = frozenset({"", "unknown", "unavailable", "none"})


async def fetch_identified_people(
    client: HomeAssistantClient, camera: CameraConfig, *, occurred_at: datetime
) -> list[str] | None:
    """Names reported around this event, in order of appearance.

    ``[]`` means the camera was checked and named nobody, which is not evidence
    of a stranger. ``None`` means there is no answer: the camera reports no
    names, or Home Assistant could not be asked. A failure here never costs the
    event.
    """
    entity_id = camera.person_name_entity
    if entity_id is None:
        return None

    occurred_at = ensure_utc(occurred_at)
    start = occurred_at - timedelta(seconds=_LEAD_SECONDS)
    end = occurred_at + timedelta(seconds=IDENTITY_WINDOW_SECONDS)

    # Usually already past: image retrieval and analysis take longer than this.
    ready_at = end + timedelta(seconds=IDENTITY_SETTLE_SECONDS)
    wait = (ready_at - now_utc()).total_seconds()
    if wait > 0:
        await asyncio.sleep(min(wait, IDENTITY_WINDOW_SECONDS + IDENTITY_SETTLE_SECONDS))

    try:
        if camera.person_name_attribute:
            history = await client.get_attribute_history(
                entity_id, camera.person_name_attribute, start=start, end=end, collapse=False
            )
        else:
            history = await client.get_state_history(entity_id, start=start, end=end)
    except HomeAssistantError as exc:
        logger.warning("ingest.identity_unavailable", entity_id=entity_id, error_code=exc.code)
        return None

    ignored = _NO_VALUE | {v.strip().casefold() for v in camera.person_name_ignore}
    names: dict[str, str] = {}
    for at, value in history:
        # The first entry is the state already in force at `start`: a name left
        # over from an earlier detection, not one reported for this event.
        if not start < at <= end:
            continue
        name = value.strip()
        if name.casefold() not in ignored:
            names.setdefault(name.casefold(), name)
    return list(names.values())
