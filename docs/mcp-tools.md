# MCP tools

hermes-home exposes its semantic history to the Hermes Agent over MCP
(Streamable HTTP). Every tool is deterministic — none of them calls a language
model. Hermes does the reasoning and the prose; this server hands it structured
facts.

## Scope, and what is deliberately absent

Hermes already owns Home Assistant's *current* state through its own
`ha_get_state`, `ha_list_entities` and `ha_call_service` tools. Nothing here
duplicates that. There is no entity passthrough, no general service calls, no
raw SQL, and no generic database access.

**One exception: the thermostat.** `home_set_thermostat` changes a device, and
it is guarded in ways a raw `ha_call_service` is not:

- It can reach only `climate.*` entities configured as thermostats, and only
  three climate services.
- It accepts only setpoints inside the configured limits and modes on the
  allowed list.
- It refuses requests the device would silently ignore.
- It reports success only when the device shows the change.
- It records every attempt.

See [sensors.md](sensors.md#thermostats).

| Layer | Owns |
|---|---|
| Home Assistant | device connectivity, deterministic automation |
| Hermes' HA tools | current state, direct device interaction |
| **hermes-home (these tools)** | **persistent semantic history, spatial topology, incidents, query primitives** |
| Hermes | reasoning, natural-language synthesis |

## Registration

```bash
hermes mcp add hermes-home --url http://localhost:8099/mcp/
```

which writes to `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  hermes-home:
    url: http://localhost:8099/mcp/
    enabled: true
```

Verify with `hermes mcp test hermes-home`.

DNS-rebinding protection is enabled on the endpoint. `localhost` and `127.0.0.1`
are always accepted; add any other Host value a client will send via
`MCP_ALLOWED_HOSTS` in `.env`.

## Two conventions that matter to a reader

**Only `uid` is exposed.** Database row ids never leave the service, so it stays
free to renumber or re-import without breaking a caller.

**Unknown is an explicit `null`, never a missing key.** A model reading a result
will infer "zero" from an absent field. `person_count: null` means *not
determinable from the image*; `person_count: 0` means *none were visible*. These
are different claims and the distinction is preserved end to end.

## Events in lists are briefs

`home_recent_events`, `home_search_events` and the `timeline` of
`home_summarize_activity` return each event as a brief: `uid`, `event_type`,
`camera`, `zone`, `occurred_at` / `occurred_at_local`, `tags`,
`identified_people`, `summary`, the
`person_count` / `vehicle_count` / `animal_count` / `package_present` values
(explicit `null` when unknown), `analysis_status`, `analyzed_by`
(`provider/model`), `duplicate_count` and `incident_uid`. `home_get_event`
returns the full event, including the whole structured observation.

The full shape ran to about 1.5 KB an event, so 20 events came to 37 KB and
Hermes, on a 64K-context model, spilled the result to disk and read it back in
pieces. A list result is also capped at about 20K characters: when events are
dropped to fit, `truncated` gives `returned`, `matched`, and a `hint` naming the
`end_time` (or `start_time`, for a timeline) that continues from where it was
cut. Text content is single-line JSON.

## The tools

### `home_recent_events(minutes=60, camera=None, zone=None, limit=20)`

Events in the last N minutes, newest first. The "what just happened" tool.

### `home_search_events(start_time, end_time, camera, zone, event_type, tags, person, limit=50)`

Time-range search. Times are ISO 8601 **with a UTC offset** — an offsetless
timestamp is rejected rather than guessed at. `event_type` matches by prefix, so
`camera.` matches every camera event. `tags` is an AND. `person` matches a whole
name in `identified_people`, ignoring case.

`identified_people` holds names a camera's own recognition reported:

| | |
|---|---|
| `["Jerry"]` | the camera named Jerry; it can be wrong |
| `[]` | the camera was checked and named nobody — **not** proof of a stranger |
| `null` | no answer: names are off for this camera, the lookup failed, or the event predates the feature |

Recognition misses people often, so an empty search by name means "not
recognised", never "was not here". The result carries a `hint` saying so.
`home_get_event` adds `identity_source`, the entity that reported the name, and
`home_summarize_activity` adds `by_identified_person`.

### `home_get_event(uid)`

Full detail for one event. Returns `{"found": false, "event": null}` rather than
erroring when the uid is unknown.

### `home_list_zones()`

Every zone, how zones connect, and which cameras observe each.

### `home_describe_home()`

Property layout plus `unobserved_zones` — the zones no camera watches. This
field exists so an agent can distinguish *nothing was recorded* from *nothing
happened*.

Each camera also carries `current_health` and `health_checked_at`, kept distinct
from `observes` and `partial_coverage`. Those say where a camera **points**;
`current_health` says whether it is **working**. A camera can be configured to
watch the backyard and be offline right now, and conflating the two is how a
dead camera reads as a quiet yard.

### `home_summarize_activity(start_time, end_time, zone, camera, limit=100)`

Deterministic tallies for a window: counts by type, zone, camera and tag, an
incident count, and the events in chronological order. Structured counts only,
never prose. `note` is set when the result was truncated, so a partial tally is
never silently reported as complete.

With a zone or camera it also carries `coverage` (see below): a count of zero
over a period with a coverage gap is not a quiet period.

### `home_list_cameras(camera=None)`

Every camera, what it watches, and whether it is currently working: `status`
(`healthy` / `degraded` / `offline` / `unknown`), `reason`, `checked_at`,
`last_healthy_at`, `offline_since`, the raw entity states, and `last_event_at`.

`last_event_at` is **not** a health signal — a camera with no events for days
may be perfectly healthy in a quiet week — and `unknown` genuinely means not
determinable, never "probably fine".

### `home_coverage(start_time, end_time, camera=None, zone=None)`

Whether a camera or zone was actually being watched during a past period.
Exactly one of `camera` / `zone`.

### `home_list_sensors(sensor=None, zone=None)`

Every configured sensor (or one, by key, name or alias; or those in a zone)
with its latest stored reading per measurement: `value`, `unit`, `status`,
`value_since`, `confirmed_through`, the configured `range`, the `limits_now`
in force (a night range may differ), and `in_range`. `kind` is `thermostat`
for a thermostat (with its `thermostat_entity`) and `sensor` for a standalone
thermometer, so "the thermostat's temperature" is never guessed from a name.

Only `status: ok` is a current reading. `stale` means this service has not
confirmed the value within three sync intervals; `unavailable`, `unknown` and
`no_record` come from Home Assistant. `in_range` is `null` whenever it cannot
be judged — never "fine".

### `home_sensor_history(sensor|zone, measurement="temperature", start_time, end_time, max_buckets=24)`

One measurement over a period (default: the last 24 hours; a window reaching
past now stops at now). Returns a `summary` (time-weighted mean, min/max with
when), a `trend` in round-numbered buckets, `out_of_range` spans (start, end,
direction, extreme, limit — `null` when no range is configured) and `unknown`
spans with a reason. Unknown time is excluded from every number. See
[sensors.md](sensors.md).

### `home_thermostat_status(thermostat=None)`

Each configured thermostat read live from Home Assistant: `now` (mode, action,
setpoint or setpoint_low/high, current temperature and humidity, preset,
fan_mode), `limits` (what may be set), `device` (its modes, presets and
min/max), `history_measurements`, and the last few `recent_changes`. `now` is
`null` when HA cannot be read or reports the device unavailable, with `status`
saying which.

### `home_set_thermostat(thermostat, temperature, low, high, mode, preset)`

Changes the thermostat. `thermostat` may be omitted when only one is
configured. `outcome` is `confirmed`, `unconfirmed`, `refused` (with
`error_code` and `detail`; nothing was sent) or `failed`. `before` and `after`
are the device's own state. `change_uid` identifies the audit row. Refusal
codes are listed in [sensors.md](sensors.md#thermostats).

Past thermostat behaviour is `home_sensor_history` with
`measurement="temperature" | "humidity" | "setpoint" | "heating"`.

### `home_energy_status(system=None)`

Each configured energy system read live from Home Assistant. `now` has
`power_w` (one entry per direction, never negative), `battery_level_percent`,
`grid_connected`, `solar_forecast_kwh` (`null` when none is configured), `other`
(operating mode and the like) and `problems`, which names every value that could
not be read. Those values are `null`; one failure does not affect the rest.
`today` is energy so far today from the stored record, up to its `end`.

### `home_energy_history(start_time, end_time, period="auto", system=None)`

Energy in kWh per flow for the window (`total`) and for each local `hour`,
`day`, `week` or `month` in it (`periods`, at most 75). Defaults to today so far.
A window reaching now ends at the last sync. `complete: false` comes with
`covers`: the part each figure is known for. `kwh: null` means nothing is known.
`partial` marks a calendar period the window cuts short. See
[sensors.md](sensors.md#energy-systems).

Power over time, battery level and outages are `home_sensor_history` with the
measurements listed under `history_measurements`.

## Coverage: how a negative answer stays honest

Any bounded, place-filtered query carries a `coverage` block, so a caller can
never read `events: []` as "nothing happened" without also seeing whether
anything was watching:

```json
"coverage": {
  "period": {"start": "...", "end": "..."},
  "complete": false,
  "cameras_considered": ["backyard"],
  "coverage_gaps": [
    {"start": "2026-09-09T03:17:00Z", "end": "2026-09-09T05:42:00Z",
     "status": "offline", "reason": "camera_entity_unavailable",
     "camera": "backyard"}
  ],
  "unknown_periods": [],
  "field_of_view": {"zone": "backyard", "status": "partial",
                    "cameras": ["backyard", "cottage"]}
}
```

`complete` is three-valued and the difference is the whole point:

| | |
|---|---|
| `true` | confirmed watched throughout |
| `false` | a known gap; see `coverage_gaps` |
| `null` | **cannot be determined** — not "fine". Health was not being recorded then. |

For a zone, `complete: true` means *at least one camera covering that zone was
working throughout every time slice* — not that all of them were, and not that
the whole zone was visible. `field_of_view` is the separate static fact and may
still be `partial` or `none`.

Full semantics in [camera-health.md](camera-health.md).

## Query context: what today is, and when the record begins

`home_recent_events`, `home_search_events`, `home_summarize_activity` and
`home_coverage` also return a `query_context` block:

```json
"query_context": {
  "now_utc": "2026-11-01T09:12:04.551Z",
  "now_local": "2026-11-01T01:12:04.551-08:00",
  "today": "Sunday 1 November 2026",
  "timezone": "America/Los_Angeles",
  "first_event_at": "2026-10-31T21:07:41.950690+00:00",
  "health_tracking_from": "2026-10-31T07:05:46.741618+00:00",
  "note": "Nothing is recorded for this period: it ends 2025-11-01T07:00:00+00:00, but this system began recording at 2026-10-31T07:05:46.741618+00:00 (Saturday 31 October 2026). Today is Sunday 1 November 2026 (America/Los_Angeles). If a recent period was meant, check the year and date used and ask again."
}
```

It exists because of a real mistake. Asked about "the evening of October 31",
the agent chose the year itself and searched 2025. The service answered
correctly — zero events, health `before_health_tracking` — and the agent
faithfully reported that nothing could be confirmed. Every statement was true
and none pointed at the wrong year.

- `today` spells out the year in the display timezone, because the year is the
  part a model most often gets wrong.
- `first_event_at` and `health_tracking_from` are when this system began
  recording, across all cameras. They say whether the service existed yet, not
  whether a particular camera was busy.
- `note` appears only when an explicit period **ends before** the earliest of
  those two times, or **starts after** now. It tells the caller to check the
  date and ask again.

It changes nothing else. Counts, events, `complete: null` and the
`before_health_tracking` unknown period are exactly what they were. A period
that health tracking covered but that had no events gets no note, because that
empty result is real. With no history recorded at all, no note is given.
`home_recent_events` carries the block without a note, since its window always
ends now.

## Example result

`home_recent_events(minutes=1440)`:

```json
{
  "window_minutes": 1440,
  "count": 1,
  "events": [
    {
      "uid": "10954427-05c3-4428-8018-950320741258",
      "event_type": "camera.person_detected",
      "source": "home_assistant",
      "source_entity_id": "image.front_door_event_image",
      "camera": "front_door",
      "zone": "front_entry",
      "zone_name": "Front Entry",
      "occurred_at": "2026-09-08T15:47:00.407990Z",
      "occurred_at_local": "2026-09-08T08:47:00.407990-07:00",
      "received_at": "2026-09-08T15:47:00.639353Z",
      "tags": ["package_present", "person_present"],
      "summary": "1 person(s) visible at Front Door.",
      "analysis": {
        "status": "ok",
        "provider": "mock",
        "model": "mock-scene-v1",
        "prompt_version": "scene-v1",
        "attempt": 1,
        "observation": {
          "scene_summary": "1 person(s) visible at Front Door.",
          "person_count": 1,
          "vehicle_count": null,
          "animal_count": null,
          "package_present": true,
          "activity": "package_delivery",
          "lighting": "artificial",
          "importance": "normal",
          "overall_confidence": "medium",
          "notable_attributes": ["person in a dark jacket"],
          "tags": ["person_present", "package_present"],
          "field_notes": {"vehicle_count": "mock provider does not evaluate vehicles"}
        },
        "error_code": null,
        "latency_ms": 0
      },
      "duplicate_count": 0,
      "incident_uid": "869cbb60-0dd2-4292-a754-2e22c705fbbf"
    }
  ]
}
```

`provider` and `model` travel with every observation on purpose: an agent can
then say how much weight the interpretation deserves, and in practice Hermes
does — it volunteered that a mock provider produced the reading above.

## Privacy

Observations describe appearance, never identity. hermes-home does no facial
recognition and no biometric matching, and keeps no plate database. Names appear
only in `identified_people`, and only for cameras set to store what their own
system reports; see [threat-model.md](threat-model.md#privacy). The `SceneObservation` schema is `extra="forbid"` and contains no
identity field, so a model has nowhere to record one even if it tried.

Event images are analyzed and discarded; only the derived observation, a content
hash, and image dimensions are retained.
