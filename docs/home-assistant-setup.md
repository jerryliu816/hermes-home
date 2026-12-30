# Home Assistant setup

The automation sends **metadata only**. It never sends image bytes — hermes-home
fetches the event still itself, which keeps the automation fast and avoids
pushing images through the automation engine.

## 1. Create a long-lived access token

Home Assistant → your profile (bottom left) → **Security** tab → **Long-lived
access tokens** → *Create token*. Copy it into `.env` as `HOME_ASSISTANT_TOKEN`.
It is shown once.

## 2. Find your real entity IDs

Developer Tools → **States**, and filter on your camera's name. For a Eufy camera
you are looking for two or three entities:

| Kind | Looks like | Used for |
|---|---|---|
| Trigger | `binary_sensor.front_door_person_detected` | fires the automation |
| Event image | `image.front_door_event_image` | the still we analyze |
| Camera | `camera.front_door` | fallback snapshot |

Check the event-image entity's **state** — it should be a timestamp such as
`2026-09-08T07:50:32.232915+00:00`, and it should change each time a new event
occurs. That timestamp is how hermes-home tells a fresh still from the previous
event's frame. If your camera does not behave this way, set
`event_image_strategy: camera_snapshot` for it in `config/cameras.yaml`.

## 3. Put the entity IDs in `config/cameras.yaml`

```yaml
cameras:
  front_door:
    name: Front Door
    camera_entity: camera.front_door                    # <- yours
    event_image_entity: image.front_door_event_image    # <- yours
    event_image_strategy: image_entity_state
    location: front_entry
    observes:
      - front_porch
      - front_walkway
```

`location` and every entry under `observes` must be a zone declared in
`config/home.yaml`, or the service refuses to start and tells you which name is
wrong.

## 4. Add the automation

Settings → Automations & scenes → Create automation → ⋮ → **Edit in YAML**.

```yaml
alias: Front Door event -> hermes-home
description: Notify hermes-home when the front door camera detects a person.
mode: queued          # a burst of detections should queue, not be dropped
max: 10

triggers:
  - trigger: state
    entity_id: binary_sensor.front_door_person_detected   # <- yours
    to: "on"

actions:
  - action: rest_command.hermes_home_event
    data:
      event_type: camera.person_detected
      camera: front_door
      entity_id: image.front_door_event_image             # <- yours
      timestamp: "{{ now().isoformat() }}"
```

And the matching `rest_command` in `configuration.yaml`:

```yaml
rest_command:
  hermes_home_event:
    url: "http://HERMES_HOST_IP:8099/api/v1/events/home-assistant"   # <- your hermes machine
    method: POST
    content_type: "application/json"
    headers:
      X-Hermes-Webhook-Secret: !secret hermes_home_webhook_secret
    timeout: 5          # hermes-home answers in milliseconds; fail fast
    payload: >-
      {
        "event_type": "{{ event_type }}",
        "camera": "{{ camera }}",
        "entity_id": "{{ entity_id }}",
        "timestamp": "{{ timestamp }}"
      }
```

Put the secret in HA's `secrets.yaml`:

```yaml
hermes_home_webhook_secret: <the same value as WEBHOOK_SECRET in .env>
```

### Why `timeout: 5` and why this cannot hurt your house

hermes-home commits the delivery and returns `202 Accepted` in a few
milliseconds, before any image retrieval or vision analysis happens. If
hermes-home is stopped, the vision provider is down, or the machine is off, the
`rest_command` fails quickly and the automation moves on. **Home Assistant never
waits on this service, and nothing about your home's operation depends on it.**

There is no retry, so a dropped connection loses the event. Home Assistant reuses
idle connections, and hermes-home keeps them open for 75 seconds
(`--timeout-keep-alive` in the `Dockerfile`) so that it is never the one to close
a connection just as a webhook is sent. With uvicorn's default of 5 seconds this
lost a Front Door event on 2026-12-30: Home Assistant logged `Server disconnected`.

## 5. `timestamp` must carry a UTC offset

`now().isoformat()` in Home Assistant includes one. A timestamp without an offset
is rejected with a 422 rather than guessed at — assuming a timezone here would
silently skew every later time-range query.

## Network note

Put both machines on the same subnet if you can. Delivery is then direct on the
local link, with no router or inter-VLAN rules in the path, and reachability is
straightforward in both directions. Across subnets it still works provided the
router forwards between them, but that is one more thing that can block the
webhook.

Two addresses matter, and **neither belongs in this repository** — both live in
your local, gitignored `.env`:

| What | Where it is configured | How to find it |
|---|---|---|
| The hermes machine's LAN address | `LAN_BIND_IP` in `.env` | `ipconfig getifaddr en0` (macOS) |
| Home Assistant's address | `HOME_ASSISTANT_URL` in `.env` | HA → Settings → System → Network |

Throughout this document `HERMES_HOST_IP` stands for the first of those.

One requirement: **`HOST` must be `0.0.0.0` in `.env`**, not `127.0.0.1`.
Loopback is the shipped default because this service watches a private home, and
binding it to the LAN should be a deliberate act. Nothing outside the hermes
machine can reach the webhook until you change it.

If the machine's DHCP lease moves it to a different address, update the
`rest_command` URL and `LAN_BIND_IP`. A DHCP reservation for the hermes
machine avoids that entirely.

## After a Home Assistant restart or reload

An `image.*` entity resets to state `unknown` when its integration reloads, and
stays there until the camera next fires — **but `/api/image_proxy/` keeps
serving the previous event's frame.** Verified on this system: a Quick Reload
set `image.front_door_event_image` to `unknown` while the proxy still returned
the same 10,763-byte JPEG from four hours earlier.

So the timestamp gate goes blind exactly when a stale frame is most likely.
hermes-home handles this with a second check: when the entity publishes no
usable timestamp, the fetched frame is compared byte-for-byte against the last
event stored for that entity. Identical bytes are rejected as
`rejected_stale_image` rather than filed under the current time; genuinely new
bytes are accepted normally.

Nothing to configure — but if you see `rejected_stale_image` in the deliveries
table shortly after restarting Home Assistant, this is why, and it is correct.

## Adding another camera

One automation per trigger entity, all sharing the same `rest_command`. Nothing
about the webhook format changes.

Add the camera to `config/cameras.yaml` (and any new zone to `config/home.yaml`),
restart, then duplicate the automation with four values changed: the trigger
entity, `event_type`, `camera`, and `entity_id`.

```yaml
alias: Garage Right motion -> hermes-home
mode: queued
max: 10

triggers:
  - trigger: state
    entity_id: binary_sensor.garage_right_motion_detected   # <- the trigger
    to: "on"

actions:
  - action: rest_command.hermes_home_event
    data:
      event_type: camera.motion                             # motion, not person
      camera: garage_right                                  # key in cameras.yaml
      entity_id: image.garage_right_event_image             # the IMAGE entity
      timestamp: "{{ now().isoformat() }}"
```

**`entity_id` must be the `image.*` entity, not the trigger sensor.** Events are
recorded against it, and the MCP camera filter resolves a camera key to its
event-image entity. Send the binary sensor instead and events will still be
stored and analyzed — but `home_recent_events(camera="garage_right")` will
silently return nothing.

Pick `event_type` to match what the sensor actually reports: a motion sensor is
`camera.motion`, a person sensor is `camera.person_detected`. The full list is
in the section below; an unknown value is rejected with a 422.

### When a camera's entity IDs no longer match its name

Home Assistant entity IDs outlive the names people use. Two cameras here were
renamed without touching their entities:

| Camera key | Display name | Entities still called |
|---|---|---|
| `garage_left` | Garage Left | `camera.driveway`, `image.driveway_event_image` |
| `left_walkway` | Left Walkway | `camera.left_side_door`, `image.left_side_door_event_image` |

Keep the entity IDs as they are — renaming them in Home Assistant breaks history
there for no gain. Record the old name under `aliases` in `cameras.yaml`
instead, and a question phrased the old way still resolves:

```yaml
garage_left:
  name: Garage Left
  aliases: [driveway, driveway camera]
  camera_entity: camera.driveway
  event_image_entity: image.driveway_event_image
```

## Names from the camera's own recognition (optional)

If your camera system recognises people, hermes-home can store the name it
reports. No automation changes: like the sensors below, it is read from Home
Assistant's recorder with the existing token. Add the entity to the camera in
`config/cameras.yaml` and restart:

```yaml
front_door:
  person_name_entity: sensor.front_door_person_name
```

- Read [what this adds to the record](threat-model.md#privacy) first.
- Keep the entity in the recorder (the default); its history is what is read.
- `No Person` and `Unknown Person` are treated as no name. Set
  `person_name_ignore` if yours uses other words.
- If the name is an attribute of an `event.*` entity, also set
  `person_name_attribute`, e.g. `person_name`.
- An event can be stored up to 16 seconds after it happens, so that a late name
  is not missed. Image analysis usually takes that long anyway.

Measured on Eufy over ten days: names appeared within 8 seconds of the trigger
and cleared about 10 seconds later, so hermes-home looks from 3 seconds before
an event to 10 seconds after. Two events seconds apart on one camera can both
get the same name.

## Sensors (thermometers and the like)

Sensors need **no automation and no `rest_command`**: hermes-home reads their
history from HA's recorder with the token it already has.

1. Pair the device in Home Assistant (a ThermoPro BLE thermometer appears on
   its own via the Bluetooth integration).
2. Optionally rename the device in HA (pencil icon on its device page) and let
   HA rename its entity IDs — e.g. to `sensor.gecko_enclosure_temperature`.
   Do this *before* adding it to hermes-home if you are going to; a rename
   afterwards needs the `entity:` lines updated (history continues under the
   same key).
3. Leave it in the recorder (the default). HA's `purge_keep_days` does not need
   to change: hermes-home keeps its own copy.
4. Run `make sensors-discover`. It lists HA's temperature, humidity and battery
   sensors, marks the configured ones, and prints a stub for the rest. Paste it
   into `config/sensors.yaml`, choose a permanent key and a zone, then
   `make restart`.
5. Check silence on real hardware once: take the battery out and confirm the
   entities go `unavailable` (for Bluetooth sensors HA does this after roughly
   15 minutes without an advertisement). That transition is what hermes-home
   records as a gap; a sensor that kept its last value would look steady.

Details: [sensors.md](sensors.md).

## Thermostat (Google Nest)

As with the sensors, there is no automation or `rest_command`. The same token
reads its history and sets it.

1. Add the Nest through HA's **Google Nest** integration. This needs Google's
   Device Access project and a Google Cloud OAuth client; follow HA's Nest
   documentation. The thermostat appears as a `climate.*` entity (here
   `climate.hallway_hallway`), with temperature and humidity sensors.
2. Run `make sensors-discover`. It prints a thermostat stub for each
   unconfigured `climate.*` entity, with the device's own setpoint limits.
   Narrow those to what Hermes may choose, add the temperature and humidity
   sensors as measurements, put it in a zone, then `make restart`.
3. Check with `make thermostat-status`. It should match the device page in HA.

The token's user must be allowed to control the thermostat. An admin token,
which this already is, can.

## Supported `event_type` values

`camera.motion`, `camera.person_detected`, `camera.vehicle_detected`,
`camera.animal_detected`, `camera.package_detected`, `camera.doorbell_pressed`.

An unknown type is rejected with a 422 listing the valid ones.

## Verifying it works

```bash
curl -i -X POST "http://$HERMES_HOST_IP:8099/api/v1/events/home-assistant" \
  -H 'Content-Type: application/json' \
  -H "X-Hermes-Webhook-Secret: $WEBHOOK_SECRET" \
  -d '{"event_type":"camera.person_detected","camera":"front_door",
       "entity_id":"image.front_door_event_image",
       "timestamp":"2026-09-08T12:00:00Z"}'
```

Expect `202` and a `delivery_uid`. Then:

```bash
make db-query SQL="SELECT uid, status, disposition FROM event_deliveries ORDER BY id DESC LIMIT 1"
```

Never `sqlite3 data/hermes-home.db` from the Mac while the service is running —
see [operations.md](operations.md#never-read-the-live-database-from-the-host).

## Energy (solar, battery, grid)

Again no automation or `rest_command`: the token is enough.

1. Set up HA's Energy dashboard first. Its entities are the ones to use.
2. List every numeric entity with
   `docker compose exec hermes-home hermes-home sensors discover --all-numeric`.
3. Copy the `powerwall` example from `config/sensors.example.yaml` into
   `config/sensors.yaml`, put in your entity IDs and zone, then `make restart`.
4. Check it with `make energy-status`.

For a solar forecast, add HA's Forecast.Solar integration once per roof plane.
Add its measurements only once its entities exist and have values.

Details: [sensors.md](sensors.md#energy-systems).
