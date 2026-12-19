# HA Phone Bridge

Full-duplex household voice for Home Assistant. One tap in the browser, or a Twilio phone call, talks to the same Home Assistant tools. Switch the realtime provider between OpenAI and Gemini in the add-on options.

This is a Home Assistant OS add-on. Secrets, phone numbers, and API keys belong only in the add-on configuration. Nothing in this repository is a household-specific value.

## Install

On Home Assistant OS, copy this `ha_voice_bridge` directory to `/addons/local/ha_voice_bridge` (the directory that contains `config.yaml`, not a parent folder). Then open **Settings → Add-ons → Add-on store**, refresh, and install **HA Phone Bridge** from the local section. Start it after you fill in the options below. The sidebar panel is **Phone Bridge**.

The add-on also publishes TCP `8099` on the host so a tunnel or a LAN browser can reach it. Do not forward that port to the internet. Phone audio must arrive through an HTTPS tunnel that you control. Browser audio can use that tunnel or the ingress panel.

Requires Home Assistant Core 2026.12 or newer. Architectures: amd64 and aarch64. The add-on uses `homeassistant_api`, so on HAOS it calls `http://supervisor/core/api` with `SUPERVISOR_TOKEN`.

## Choose a provider

Set **Realtime provider** to `openai` or `gemini`.

| | OpenAI | Gemini |
| --- | --- | --- |
| Default model | `gpt-realtime-2.1-mini` | `gemini-live-1` |
| Default voice | `marin` | `Puck` |
| Phone audio | 8 kHz G.711 μ-law passed through (`audio/pcmu`, no rate field) | 8 kHz μ-law converted to 16 kHz PCM in, 24 kHz PCM converted back to 8 kHz μ-law out |
| Browser audio | 16 kHz PCM captured in the page, resampled to 24 kHz PCM | 16 kHz PCM in, 24 kHz PCM played in the page |

Paste only the key for the provider you selected. Leave the other key empty. Optional **OpenAI input transcription model** fills in the caller's side of the transcript. Leave it empty to skip that, unless **Log call transcripts** is on, which then uses `gpt-4o-mini-transcribe` so the caller's words are logged too. The assistant transcript still appears either way.

OpenAI turn-taking uses semantic voice activity detection instead of silence detection. **OpenAI turn eagerness** defaults to `auto` (the same as `medium`). Set it to `low` if the assistant still starts talking during a pause on the phone; `low` waits longer, `high` answers sooner. **OpenAI noise reduction** defaults to `near_field`, which is the right profile for a handset. Use `far_field` for a room microphone, or `off` to disable it. When the caller speaks over the assistant, the bridge sends Twilio `{"event": "clear", "streamSid": ...}` immediately and drops audio already queued for that reply.

Changing the provider takes effect on the next call. Restart the add-on after you save options.

## Browser voice page

Open the **Phone Bridge** panel (ingress) or `http://<ha-host>:8099/`. The page is a small standalone web app: tap to talk, end call, mute, a live status light, the active provider, and a collapsible transcript. Audio is full duplex. Speaking over the assistant stops playback (barge-in).

Microphone access needs a secure context. Ingress and an HTTPS tunnel both qualify. iOS Safari can add the page to the Home Screen; the manifest scope is the voice page.

**Browser voice key** is optional. Leave it empty when only logged-in Home Assistant users can open ingress. If the host port is reachable on your LAN, set a key and open `/?key=YOUR_KEY` once. The page stores it in an HttpOnly cookie. `/api/status` uses the same key. `/api/health` stays open and reports only the provider name and model.

The page and phone calls share one daily minute budget. When Home Assistant ingress supplies `X-Remote-User-Display-Name` or `X-Remote-User-Name`, the browser session greets that signed-in user by first name as soon as the realtime session is ready.

## Twilio

You need a Twilio account, a voice-capable number, and a public HTTPS hostname that reaches this add-on with WebSockets enabled.

1. Set **Public base URL** to that origin with no path and no trailing slash, for example `https://voice.example.com`. Twilio signatures are checked against this URL, not against the internal Host header. If this does not match the URL Twilio requested, every call is rejected.
2. Set the Twilio account SID, auth token, and **Twilio from number** (E.164). The from number is the caller ID for outbound alerts.
3. Set **Allowed callers** to the E.164 numbers that may call the house. This list is the security allowlist. An empty list rejects every inbound call. Withheld, anonymous, missing, and Twilio's anonymous caller id `+266696687` are rejected with `<Reject reason="rejected"/>` before any realtime session starts.
4. Optionally set **Caller names** to greet household callers by name. Each entry is a display name plus a number, for example `Alex: +15550001111`, `+15550001111=Alex`, or `Alex <+15550001111>`. Numbers are matched after E.164 normalization, so spaces and dashes still match. **Caller names** is only a display-name lookup: a number listed there cannot call in unless it is also on **Allowed callers**. You may also put a name on an **Allowed callers** entry; the number is still what the allowlist checks. When a mapped caller connects, the assistant greets them once by first name, for example "Hey Alex, what can I do for you?". An allowlisted caller with no mapped name hears a short greeting with no guessed name. Later turns do not repeat the greeting. Phone numbers are not recited.
5. In the Twilio console, on the phone number, set **A call comes in** to **Webhook**, **HTTP POST**, `https://voice.example.com/twilio/voice`. You do not configure the media-stream URL in Twilio. The webhook returns `<Connect><Stream url="wss://voice.example.com/twilio/media">` with no query string. Twilio strips query parameters from `<Stream url>` and reports handshake error 31920 when the upgrade is rejected. The stream token travels in `<Parameter name="token">`.

The media WebSocket accepts the upgrade, then waits briefly for Twilio's `start` event. The call continues only when `start.customParameters.token` is a stream token this process just issued and signed with the Twilio auth token. A `token` query parameter, when a client sends one, is checked the same way and must match the start-event token if both are present. A missing, copied, mismatched, or expired token is closed with `1008` before a provider session starts.

## Cloudflare Tunnel

Point the tunnel at this add-on, not at the Home Assistant UI and not at the ingress path. Ingress paths contain a token and are the wrong webhook target.

**Cloudflared add-on** on the same HAOS box (hostname inside the hassio network):

```yaml
additional_hosts:
  - hostname: voice.example.com
    service: http://ha_voice_bridge:8099
```

**cloudflared on the host**, using the published port:

```yaml
ingress:
  - hostname: voice.example.com
    service: http://127.0.0.1:8099
  - service: http_status:404
```

Create a DNS record for that hostname in Cloudflare. WebSockets are on by default. Then set **Public base URL** to `https://voice.example.com` and use that same origin in the Twilio voice webhook.

`/api/alert` ignores tunnel traffic on purpose. A request that carries `CF-Connecting-IP`, `X-Forwarded-For`, `X-Real-IP`, or `Forwarded` is refused, even when the proxy itself has a private address. Home Assistant automations must call the add-on directly.

## Urgent alerts from automations

`POST http://ha_voice_bridge:8099/api/alert` with JSON:

```json
{"to": "+15551230000", "title": "Water leak", "message": "The kitchen leak sensor is wet.", "context": {"entity_id": "binary_sensor.kitchen_leak"}}
```

Requirements, all enforced in code:

- The TCP peer is a private, loopback, or link-local address, and none of the forwarding headers above are present.
- If **Alert shared secret** is set, the request includes header `X-Alert-Secret` with that exact value. Set this. An empty secret allows any direct private peer, including anything else on the hassio network.
- `to` is on **Alert destinations**. If that list is empty, **Allowed callers** is used instead. Unknown numbers are not dialed.
- Twilio and **Public base URL** are configured, and the daily minute cap is not already spent.

The response includes `call_sid` and the last four digits of the destination. It does not echo the full number. When the phone is answered, the assistant speaks the title and message first, then answers follow-up questions with the Home Assistant tools. Outbound alerts do not play the inbound pickup greeting. An early "Hello?" does not cancel the alert before it is spoken. If the destination number is on **Caller names**, the assistant is told that person's name so it can address them naturally. Unanswered alerts expire after 10 minutes. Twilio's own `TimeLimit` is set to the remaining per-call or daily budget, whichever is smaller. Add-on logs record secret-free call lifecycle events such as alert injected and first TTS audio sent.

**Outbound voicemail detection** is on by default. Alert calls ask Twilio for asynchronous answering-machine detection, so a person who answers is connected with no extra wait. Twilio posts the result to `https://voice.example.com/twilio/amd`. That callback is signature-checked against **Public base URL**, the same way as `/twilio/voice`. If a machine answers, the assistant stops talking to the greeting. **Outbound voicemail action** defaults to `leave_message`: after the beep, Twilio speaks the alert title and message once and hangs up. Set it to `hangup` to end the call without leaving a message. Fax detections hang up. Turn detection off only if you want the previous behavior of treating every pickup as a live conversation.

Copy `examples/home_assistant.yaml` from this repository (the same YAML is below). Replace the placeholder entity ids and `+15551230000`. Store the shared secret in Home Assistant `secrets.yaml` under `ha_voice_bridge_alert_secret`, and put the same value in the add-on option. Do not commit the real secret.

```yaml
rest_command:
  voice_bridge_alert:
    url: "http://ha_voice_bridge:8099/api/alert"
    method: POST
    content_type: "application/json"
    timeout: 20
    headers:
      X-Alert-Secret: !secret ha_voice_bridge_alert_secret
    payload: >
      {{ {
        "to": to,
        "title": title,
        "message": message,
        "context": context | default({})
      } | tojson }}

automation:
  - id: voice_bridge_leak_alert
    alias: Voice bridge leak alert
    mode: single
    triggers:
      - trigger: state
        entity_id: binary_sensor.REPLACE_ME_leak
        to: "on"
    actions:
      - action: rest_command.voice_bridge_alert
        data:
          to: "+15551230000"
          title: "Water leak"
          message: "A leak sensor just opened. Ask which sensor if they want the details."
          context:
            entity_id: binary_sensor.REPLACE_ME_leak

  - id: voice_bridge_alarm_triggered
    alias: Voice bridge alarm triggered
    description: Fires when the panel enters triggered. It does not fire on disarm.
    mode: single
    triggers:
      - trigger: state
        entity_id: alarm_control_panel.REPLACE_ME
        to: "triggered"
    actions:
      - action: rest_command.voice_bridge_alert
        data:
          to: "+15551230000"
          title: "Alarm triggered"
          message: "The alarm is triggered. Tell them the panel state and any open sensors the tools report."
          context:
            entity_id: alarm_control_panel.REPLACE_ME
```

## What the assistant can do

At the start of a call the bridge loads states and areas once and appends a compact list of controllable entities (grouped by area, `entity_id (Friendly Name) [state]`) to the session instructions. The model can then call `call_service` directly. That snapshot is reused for about 12 seconds by later searches and the household summary, then refreshed. Alarm panels, locks, entities whose names are permanently blocked (disarm, unlock, and the same family), and anything in **Extra blocked entities** are not put in that list.

Read tools see every entity the Core REST API returns, including entities hidden from Assist:

- `search_entities` matches words across the entity id, friendly name, area, and current state. Underscores, punctuation, and simple plurals are ignored, so "living room light" finds `light.living_room_main_lights` in the Living Room area. Multi-word queries keep partial matches and rank fuller coverage first. Active states rank ahead of off or unavailable. Pass `state` such as `on` to list active entities. Status and indicator LEDs are omitted from light listings. `select` and `input_select` results include `options`.
- `get_entity_state`
- `get_entity_history` (1 to 168 hours)
- `list_areas`
- `get_summary` — alarm panels, who is home, open doors/windows/covers, active leak, smoke, gas, CO, safety, tamper, or problem sensors, and real lights that are on
- `get_service_schema` — Home Assistant service descriptions and fields, defaulting to the `script` domain, so a parameterized script can be called with the right `service_data`

Camera stream tokens, passwords, PINs, coordinates, and entity pictures are not copied into tool results. `get_summary` and `search_entities` return entity id, state, friendly name, device class, unit, area, last changed, and select options when present.

`call_service` runs only domains in **Allowed control domains**. The default list is `light`, `switch`, `scene`, `climate`, `media_player`, `input_boolean`, `select`, and `script`.

## Security guardrails

These blocks are constants in code. Add-on options cannot turn them off, and the model prompt is not what enforces them. A blocked call returns `blocked: true` and the text "Blocked for security" so the assistant tells the caller. Home Assistant is not called.

Always refused:

- `alarm_control_panel` and `alarmo` disarm, bypass, trigger, and code-clear services, including `alarm_disarm`, `alarm_trigger`, and `alarm_arm_custom_bypass`
- `lock.unlock` and `lock.open`, even if `lock` is added to the control allowlist
- any service whose name contains disarm, bypass, or code-clear
- entity ids whose object id has a token of `disarm`, `bypass`, `unlock`, `alarm_trigger`, `clear_code`, or `code_clear` (so `script.turn_on` on `script.disarm_alarm` is refused; a sensor named `unlocked` is not)

Arming (`alarm_arm_home` and similar) and `lock.lock` are not in that permanent list. They still fail closed unless you add `alarm_control_panel` or `lock` to **Allowed control domains**. Leave those domains off unless you have decided that arming or locking by voice is acceptable. Unlock and disarm stay blocked either way.

**Extra blocked services** takes `domain.service` globs such as `cover.open_cover`. **Extra blocked entities** takes entity globs such as `cover.garage*`. Use both for the garage door. Matching is case-insensitive.

A script that unlocks a door or disarms an alarm under an innocuous entity id is not something a name filter can see. Do not expose that kind of script to this add-on.

## Time limits and logs

**Max minutes per call** defaults to 10. **Max minutes per day** defaults to 30, shared by the browser and the phone, reset at midnight in **Usage timezone** (IANA name, default `UTC`). At the start of a call that is already over the daily cap, Twilio hears a short message and the call hangs up. During a live session the assistant is asked to say a one-sentence goodbye, then the call ends. Browser sessions stop the same way.

`/api/status` reports the provider, model, active sessions, daily minutes used, and the last call with the phone number masked (`+***` and the last four digits). The optional audit log `/data/call_audit.jsonl` stores the full number. Turn **Write call audit log** off to stop writing it. Usage totals live in `/data/usage.json`. In-memory reservations keep overlapping calls from spending the same minutes twice. A reservation is not written to disk, so a crash cannot pin the day's budget.

**Log call transcripts** is off by default. Turn it on to write final caller and assistant lines, plus each tool name, its arguments, and a short ok/error/count result, to the add-on log at info level. API keys, tokens, passwords, and fields named like a code or secret are redacted. Setting **Log level** to `debug` logs the same lines even when the option is off. The lines are not written to the call audit file.

## Local development

Outside HAOS, from the repository root:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
export HA_URL="http://127.0.0.1:8123"
export HA_TOKEN="a long-lived access token"
export OPENAI_API_KEY="sk-..."
export DATA_DIR="$PWD/.voicebridge-data"
python -m voicebridge
```

`SUPERVISOR_TOKEN`, when set, always wins over `HA_URL` and `HA_TOKEN`. Environment variables override `/data/options.json` (or `OPTIONS_PATH`). Comma-separated lists map onto the list options. The page listens on `0.0.0.0:8099` unless `HOST` and `PORT` are set.

```bash
pytest
```

## Troubleshooting

- Inbound calls return 403 before TwiML: **Public base URL** does not match the URL Twilio signed, or the auth token is wrong.
- Outbound alerts talk to a voicemail greeting: confirm **Outbound voicemail detection** is on and that the tunnel forwards `POST /twilio/amd`. A 403 on that callback means the signed URL does not match **Public base URL**.
- Calls ring once and die: the caller is not on **Allowed callers**, the caller id was withheld, or the daily cap is spent. Check the add-on log and `/api/status`.
- The webhook works but the audio socket closes: the tunnel is not forwarding WebSockets, or the provider API key for the selected provider is empty.
- `/api/alert` returns 403 from an automation: the request is not a direct private connection, a proxy header is being added, or the destination is not allowlisted. Call `http://ha_voice_bridge:8099/api/alert` from Home Assistant, not through the public hostname.
- `/api/alert` returns 401: `X-Alert-Secret` does not match.
- The Phone Bridge panel loads without styles: the ingress base path was missing. Reload the panel. The page sets `<base href>` from `X-Ingress-Path`.
- The assistant talks over the caller: semantic turn detection and the Twilio clear event stop playback when the caller speaks. Set **OpenAI turn eagerness** to `low` if it still cuts in during pauses.
- A named light is not controlled: the preloaded list and word search match the friendly name and area, including plurals such as "lights". The entity's domain has to be in **Allowed control domains**.
- The add-on log has no transcript: turn on **Log call transcripts**. Caller text also needs a transcription model; an empty model uses `gpt-4o-mini-transcribe` when that option is on.
