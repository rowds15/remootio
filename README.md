# Remootio Home Assistant Integration

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)

Complete Home Assistant integration for Remootio garage door controllers with UI-based configuration, device registry support, real-time push updates, and advanced monitoring capabilities.

> **About these additions.** This work is based on the integration by
> [rowds15](https://github.com/rowds15/remootio), version 2.7.8. Door control,
> configuration and the existing sensors are that code. Added on top of it:
> who operated the door (key number and name), a Logbook line per operation,
> a "recent operations" sensor with a dashboard card, key names and key
> notices, notification blueprints and an optional record of key changes.
> Changes to the existing code are listed in
> [Changes to the original code](#changes-to-the-original-code).

## Features

### Full Door Control
- Open/close garage door directly from Home Assistant
- Real-time door status via persistent WebSocket event listener (`local_push`)
- **Toggle button** for Android Auto / CarPlay compatibility

### Real-Time Updates
- Persistent authenticated WebSocket connection receives `StateChange` events instantly — no polling delay
- Automatic reconnection with exponential backoff (5 s → 10 s → … → 60 s cap)
- Replayed events from the device's 100-event buffer are deduplicated by event counter
- Keepalive is a state `QUERY` every 45 s, so even a lost `StateChange` event can't leave the door state stale for more than ~45 s
- After every open/close/toggle command, a one-shot re-check ~30 s later confirms the door's settled state
- Falls back to 30-second polling only when the event listener is not connected

### Modern Integration
- **UI-based setup** — Configure via Home Assistant's Integrations page
- **HACS support** — Easy installation and updates
- **Device Registry** — Proper device and entity management
- **Reconfiguration** — Update settings without removing the integration
- **Diagnostics** — Download a redacted diagnostics report from the HA UI for troubleshooting

### Activity Tracking
- **Operation count** — persistent counter of how many times channel 1 has opened (survives HA restarts)
- **Last opened / last closed** — UTC timestamps updated on every state transition

### Who operated the door
- **Logbook lines** next to the door: `operated by <name> via <wifi|bluetooth|internet>`, `opened without Remootio`, `manual button`, `device open for 5 minutes`, and `open time: <duration>` after each closing
- **Recent operations sensor** — the last 10 operations, ready for a dashboard card
- **Left-open duration** — the card entry grows at 15, 30 min, 1, 4, 8 and 24 h while the door stays open, and shows the from–to interval once it closes
- Texts in English and Catalan; other languages only need a translation file

### Keys
- **Key names** managed in the integration options (add, rename, reassign, remove, import a list). Names are unique
- **Unknown keys** raise a Repairs notice with a fix button
- **Removed keys** are deleted from the list and announced
- **Record of key changes** (optional, off by default): see [Recording modes](#recording-modes)

### Multi-Channel Alerts (via automations)
- **Push notifications** — Loud, persistent alerts on your phone
- **Email notifications** — Detailed alerts with timestamps
- **Voice announcements** — Text-to-speech alerts via smart speakers

### Smart Monitoring (via automations)
- **Left Open Alerts** — Notification when door is left open
- **Night Alerts** — Special notifications for nighttime activity
- **Daily Summaries** — Daily report of door activity

## Requirements

- **Home Assistant** 2023.1 or newer
- **Remootio device** (any model with API support)
- **HACS** (Home Assistant Community Store) — for easy installation
- The new features have been tested on Home Assistant 2026.12 with a Remootio 3 (firmware 2.55)
- Dashboard card only: [Mushroom](https://github.com/piitaya/lovelace-mushroom), installed from HACS

## Installation

### Option 1: HACS (Recommended)

1. Open HACS in Home Assistant
2. Click the three dots in the top right corner
3. Select "Custom repositories"
4. Add this repository URL and select "Integration" as the category
5. Click "Add"
6. Search for "Remootio" in HACS
7. Click "Download"
8. Restart Home Assistant

### Option 2: Manual Installation

1. Download the latest release
2. Copy the `custom_components/remootio` folder to your Home Assistant's `custom_components` directory
3. Restart Home Assistant

### Updating from 2.7.8

Nothing has to be reconfigured. Existing entities keep their ids and **no record
is turned on by itself**. A full restart of Home Assistant is required.

## Configuration

### 1. Get Your Remootio API Keys

1. Open the Remootio app on your phone
2. Go to **Settings** > **API Access**
3. Enable API access
4. Note down:
   - **API Secret Key** (64-character hex string)
   - **API Auth Key** (64-character hex string)
   - **Remootio IP address** on your network

### 2. Add the Integration

1. Go to **Settings** > **Devices & Services**
2. Click **+ Add Integration**
3. Search for "Remootio"
4. Enter your device details:
   - **Host/IP Address**: Your Remootio device's IP (e.g., `192.168.1.100`)
   - **API Secret Key**: 64-character hex string from the app
   - **API Auth Key**: 64-character hex string from the app
   - **Device Name**: A friendly name (e.g., "Garage Door")
5. Click **Submit**

The integration will validate your connection and create all entities automatically.

### 3. Key names and recording (optional)

Open **Settings** > **Devices & Services** > Remootio > **Configure**.

- **Add a key**: the key number as shown in the Remootio app and the holder's name. Key 255 is the API itself and cannot be edited.
- **Manage a key**: rename it (same person), reassign it (another person) or remove it.
- **Import keys**: paste one `number|name` per line.
- **Record of key changes**: the recording mode.

The Remootio API sends **nothing when a key is created**: add new keys here, or
wait for the Repairs notice that appears the first time an unknown key is seen.
While the key list is empty no key notices are shown.

#### Key numbers

| Number | Key |
|--------|-----|
| 0 | Master (administrator) key, fixed |
| 1 | Guest key, created by the app |
| 2 | Smart home link (observed) |
| 255 | The API, fixed (Home Assistant's own commands) |
| Others | Assigned by the device, and reused after a key is removed |

#### Recording modes

| Mode | What is stored |
|------|----------------|
| None (default) | Only the key list |
| Local (SQLite) | Key changes (not door operations) in `/config/remootio_events/key_history.sqlite`. A management history, **not** tamper-proof evidence |
| External (PostgreSQL) | **Not usable yet**, see below |

**About the external mode.** It is meant for people who need a durable record
of who operated the door. The integration writes every device event and key
change to an append-only file, `/config/remootio_events/spool.jsonl`; a separate
program on another host (the *writer*) reads it over a restricted SSH key and
stores it in PostgreSQL, where rows are chained by hash so that later changes
can be detected. The writer, the database schema and the helper scripts are
**not part of this repository yet**; they will be documented when they are
published. Until then the integration does not allow turning this mode on,
because it requires a confirmation from a running writer.

## Entities Created

After setup, you'll have the following entities:

| Entity | Type | Description |
|--------|------|-------------|
| `cover.garage_door_channel_1` | Cover | Channel 1 — open/close control with status |
| `button.garage_door_toggle_channel_1` | Button | Channel 1 toggle (Android Auto / CarPlay) |
| `button.garage_door_toggle_channel_2` | Button | Channel 2 trigger (Android Auto / CarPlay) |
| `sensor.garage_door_operation_count_channel_1` | Sensor | Number of times channel 1 has opened (persisted across restarts) |
| `sensor.garage_door_last_opened_channel_1` | Sensor | Timestamp of last channel 1 open |
| `sensor.garage_door_last_closed_channel_1` | Sensor | Timestamp of last channel 1 close |
| `sensor.garage_door_recent_operations` | Sensor | Number of operations kept; the list is in the `operations` attribute (not stored by the recorder) |
| External log writer | Sensor (diagnostic) | Only in external mode |

Entity ids depend on the Home Assistant language and area, so check yours in **Developer tools**.

The device will appear in your Device Registry with manufacturer "Remootio" and model "Garage Door Controller".

### Dual-output devices (e.g. Remootio 3)

Remootio 3 supports two independent control outputs (e.g. a "full open" and a "walk/partial open" connection). The Remootio WebSocket API uses separate action types for each output (`TRIGGER` for the primary, `TRIGGER_SECONDARY` for the secondary) and provides no queryable state for the secondary output.

For this reason, **Channel 2 is exposed as a button only** — pressing it fires `TRIGGER_SECONDARY` on the device, identical to pressing the second button in the Remootio app. Channel 1 remains a full cover entity with open/closed state tracking.

## Android Auto / CarPlay

The integration includes **Toggle button** entities that work with Android Auto and CarPlay through the Home Assistant Companion App.

### Setup for Android Auto

1. Install the **Home Assistant Companion App** on your Android phone
2. Open the app and go to **Settings** > **Companion App** > **Android Auto**
3. Enable Android Auto integration
4. Add `button.garage_door_toggle_channel_1` (and/or channel 2) to your favorites
5. The button will appear in Android Auto when connected to your car

### Setup for CarPlay

1. Install the **Home Assistant Companion App** on your iPhone
2. Open the app and go to **Settings** > **Companion App** > **CarPlay**
3. Configure which entities appear in CarPlay
4. Add `button.garage_door_toggle_channel_1` (and/or channel 2)
5. The button will appear in CarPlay when connected to your car

**Note:** The toggle buttons send a TRIGGER (channel 1) or TRIGGER_SECONDARY (channel 2) command — identical to pressing the corresponding button in the Remootio app.

## Dashboard card

`dashboard/gen_mushroom_card.py` writes the YAML of a card with the recent
operations. The card **needs [Mushroom](https://github.com/piitaya/lovelace-mushroom)
installed** (HACS); it was chosen for its presentation options, which give a
clear dashboard. Run the script on any computer with Python 3 (it does not connect to Home
Assistant):

```bash
python3 dashboard/gen_mushroom_card.py > card.yaml
# blocks, entity ("auto" = found by the card itself), title
python3 dashboard/gen_mushroom_card.py 10 auto "Recent operations" > card.yaml
# add --section to paste it as a whole dashboard section
```

Paste the result in the card's YAML editor. With more than one Remootio, give
each card its entity id instead of `auto`.

## Notifications

Pick **blueprints** (filled in from a form) or **separate automations** (plain
YAML that you can change freely). Do not use both for the same notice.

### Blueprints

Copy the files to `config/blueprints/automation/remootio/`, restart, and go to
**Settings** > **Automations & scenes** > **Blueprints**.

| File | What it does |
|------|--------------|
| `door_left_open.yaml` | Warns at 5, 15, 30 min, 1, 4, 8, 24 h; optional "close" button in the mobile notification |
| `door_opened_closed.yaml` | Door opened and/or closed |
| `key_notifications.yaml` | Unknown and removed keys |

The first two can notify the Companion app, Telegram or any other action.
Blueprints cannot read translation files, so their texts (English, Catalan) are
inside the YAML.

### Separate automations

In `examples/automations/en` and `examples/automations/ca`. Replace
`cover.YOUR_DOOR`, `notify.mobile_app_YOUR_PHONE` and `YOUR_TELEGRAM_BOT`, and
delete the notification actions you do not use. `door_left_open_alert.yaml` and
`door_close_from_notification.yaml` go together.

> Before closing a door remotely, make sure that nothing and nobody is in the way.

## Events

| Event | When | Data |
|-------|------|------|
| `remootio_event` | Every frame from the device, replays included | `entry_id`, `source`, `event` |
| `remootio_operation` | Once per operation | `entry_id`, `entity_id`, `event_type` (`relay_trigger`, `opened_without_key`, `manual_button`, `left_open`, `closed`), `key_nr`, `key_name`, `key_type`, `via`, `cnt`; `minutes`/`seconds` where they apply |
| `remootio_unknown_key` | A key that is not in the list was seen | `entry_id`, `key_nr`, `reason` |
| `remootio_key_removed` | A key was removed on the device | `entry_id`, `entity_id`, `key_nr`, `name` |

A `relay_trigger` is a command sent to the door with a key; it does not prove
that the door moved, or which person used the key.

## Known limits

- The device allows one API connection, and events that happen while no client is connected are **not resent** (observed with firmware 2.55).
- Creating a key sends no event.
- After a device restart its first events never arrive. The restart is inferred from the event counter going back, and a drop of less than 100 can go unnoticed.
- An opening with no Remootio command (remote control, wall button, by hand) cannot be attributed to anyone. If the event of a command were lost, its opening would look the same.
- The "left open" card entry and the "device open for…" Logbook line only appear if **Notify if left open** is enabled in the Remootio app (in the settings of the wired magnetic status sensor); the time set there (20 s to 4 h) is the one used. Set it and save it explicitly: the app may not show what the device has stored. A new time does not apply to an opening that has already exceeded it. The duration logged when the door closes, and the blueprints and automations, do not depend on this setting. Observed with firmware 2.55. Card durations after the first warning are computed by Home Assistant; if the closing is never received, no end time is shown.
- The `for:` timers of the notifications start again when Home Assistant restarts.
- Not tested with real hardware: the manual button. Not tested on a real installation: the SQLite mode and completing a key from the Repairs notice.

## Changes to the original code

- `api.py`: optional `on_event` hook. After an open command on a closed door the command connection now waits for the `open` event (up to 8 s) instead of a fixed silence; before, that event could fall between closing this connection and the listener reconnecting, and was lost (1 of 63 commands measured).
- `coordinator.py`: passes the expected state to the command.
- `__init__.py`, `const.py`, `config_flow.py`, `sensor.py`, translations: the options flow and the new features.
- New modules hold the rest. `manifest.json` is unchanged (no new requirements).
- Tests: five existing tests adapted to the two changes above and the new default options; new tests added.

### Examples of your own automations

The integration provides the cover entity, so any automation can be built on it.

### Example: Door Left Open Alert

```yaml
automation:
  - alias: "Garage Door Left Open Alert"
    trigger:
      - platform: state
        entity_id: cover.garage_door
        to: "open"
        for:
          minutes: 10
    action:
      - service: notify.mobile_app_your_phone
        data:
          title: "Garage Door Alert"
          message: "The garage door has been open for 10 minutes!"
```

### Example: Night Opening Alert

```yaml
automation:
  - alias: "Garage Door Night Opening"
    trigger:
      - platform: state
        entity_id: cover.garage_door
        to: "open"
    condition:
      - condition: time
        after: "22:00:00"
        before: "06:00:00"
    action:
      - service: notify.mobile_app_your_phone
        data:
          title: "Night Alert"
          message: "Garage door opened at {{ now().strftime('%H:%M') }}"
```

## Reconfiguring

To update your device settings:

1. Go to **Settings** > **Devices & Services**
2. Find the Remootio integration
3. Click the three dots menu
4. Select **Reconfigure**
5. Update your settings and click **Submit**

## Diagnostics

You can download a diagnostics report to help with troubleshooting:

1. Go to **Settings** > **Devices & Services**
2. Find the Remootio integration and click on the device
3. Click the three dots menu and select **Download Diagnostics**

The report includes relay state, update interval, and last update status. API keys are automatically redacted from the output.

## Troubleshooting

### Integration Not Found

- Ensure you've restarted Home Assistant after installation
- Check that the `custom_components/remootio` folder exists with all files

### Cannot Connect

- Verify the IP address is correct and the device is online
- Ensure the Remootio device and Home Assistant are on the same network
- Check that WebSocket port 8080 is not blocked

### Invalid API Keys

- Double-check the API Secret Key and Auth Key (64 characters each)
- Regenerate the keys in the Remootio app if needed
- Ensure you haven't swapped the Secret and Auth keys

### No Entities After Update

After updating integration files on disk, Home Assistant must be **fully restarted** (not just reload the integration or remove/re-add it) to load the new code. Remove and re-add the integration only after restarting HA.

### Door Status Not Updating

The integration maintains a persistent WebSocket connection that receives `StateChange` events in real time. If the connection drops, it reconnects automatically with exponential backoff — door state should update within seconds of a reconnect.

When the event listener is connected, the integration operates as push (`local_push`) with **no separate polling connection** — instead the listener's 45 s keepalive is a state `QUERY` on the live connection, which re-syncs the door state even if a pushed event was lost. A further one-shot re-check runs ~30 s after every command, once the door has finished moving. 30-second polling only activates as a fallback if the listener is not running (e.g., immediately after HA starts before the first connection is established, or during a reconnect window).

If state stops updating:
- Check Home Assistant logs for `remootio` — reconnect attempts are logged at warning level
- Enable debug logging (see below) to see every QUERY response and every accepted or skipped `StateChange` event (with its event counter), which shows why an update was missed
- Verify the Remootio device is online and reachable on port 8080
- If the issue persists after several minutes, restart Home Assistant and remove/re-add the integration

### Door Command (Open/Close) Timing Out

The Remootio device only accepts one WebSocket connection at a time. When you open or close the door, the integration briefly pauses the event listener, sends the command on a dedicated connection, then restarts the listener — which re-queries the door state as part of its connect handshake, so any change caused by the command is picked up immediately. This takes a few seconds. If you see timeout errors after commands, check that nothing else is holding a WebSocket connection to the device.

### Logs

Enable debug logging by adding to `configuration.yaml`:

```yaml
logger:
  default: info
  logs:
    custom_components.remootio: debug
```

## Technical Details

### Communication Protocol
- Uses Remootio WebSocket API v3
- AES-CBC encryption with PKCS7 padding
- HMAC-SHA256 authentication
- Challenge-response authentication flow with per-session encryption keys
- WebSocket protocol-level ping disabled — the Remootio device does not respond to pings
- Encrypted `QUERY` sent every 45 s as the keepalive (instead of the app-level `PING`), so each keepalive also re-syncs the door state; a watchdog force-closes the connection if nothing is received for 90 s, so a silently-dropped connection triggers a reconnect instead of hanging

### Connection Model
- `local_push`: persistent authenticated WebSocket connection receives `StateChange` events in real time
- When event listener is active, no separate polling connection is opened — state arrives via pushed events plus the listener's own keepalive QUERYs
- After a command, the listener's reconnect QUERY may report the in-transit state; a settle re-check ~30 s later (QUERY on the listener, or a poll if it is down) confirms the final state
- 30-second polling activates only as a fallback when the listener is not connected
- Trigger commands (open/close/toggle) temporarily pause the listener to get exclusive WebSocket access, then restart it

### Reconnection
- Exponential backoff: 5 s → 10 s → 20 s → … → 60 s cap
- Events replayed from the device's 100-event buffer are deduplicated by event counter

### Persistence
- The operation count and recent operations sensors use `RestoreEntity` to survive HA restarts
- All other sensor state is derived live from real-time events

### Dependencies
- `cryptography` (included in Home Assistant Core)
- `websockets` (included in Home Assistant Core)

### Security
- All communication encrypted with AES-256
- MAC validation on all frames
- Local network only — no cloud required
- API keys stored securely in Home Assistant and redacted from diagnostics output

## Migration from YAML Configuration

If you were using the previous YAML-based configuration (`remootio_custom`):

1. Remove the old configuration from `configuration.yaml`
2. Delete the `custom_components/remootio_custom` folder
3. Install this integration via HACS or manually
4. Set up via the UI as described above
5. Update any automations to use the new entity IDs (e.g., `cover.garage_door`)

## Contributing

Found a bug or have a feature request? Please open an issue on GitHub.

## License

This project is provided as-is for personal use with Remootio garage door controllers.

## Credits

- Remootio WebSocket API documentation: https://github.com/remootio/remootio-api-documentation
- Home Assistant: https://www.home-assistant.io/
