# Changelog

## 1.0.10

- Outbound `/api/alert` calls use Twilio Async Answering Machine Detection by default. Human pickup still connects immediately. When a machine or fax answers, the live assistant stops instead of talking to the greeting. The default action leaves one XML-escaped alert message after the beep and hangs up. Set `outbound_voicemail_action` to `hangup` to end the call without leaving a message. `/twilio/amd` checks Twilio signatures the same way as `/twilio/voice`.

## 1.0.9

- Outbound `/api/alert` calls speak the alert out loud as soon as the realtime session is ready. The alert turn tells the model to say the alert text first and not call tools. Early pickup "Hello?", noise, or a tool call cannot cancel the alert before it is spoken. Add-on logs record secret-free call lifecycle events: alert injected, first TTS audio sent, response done, and barge-in.
- Inbound and browser sessions greet once at connect with a short line such as "Hey Alex, what can I do for you?". Standing session instructions no longer tell the model to greet on every turn. After that pickup greeting, replies go straight to the request with no repeated greeting, name prefix, or filler.
- Action searches rank controllable entities such as `script.*` ahead of read-only entities such as `button.*`, and mark read-only results. `search_entities` treats `room` and `area` as synonyms, so a room question can match `*_area` sensors.

## 1.0.8

- Inbound calls and browser sessions greet the caller immediately when the realtime session is ready. Mapped household callers are greeted by first name. Unmapped callers get a warm greeting with no guessed name.
- Add-on option `caller_names` maps phone numbers to display names. `allowed_callers` remains the inbound security allowlist. Browser and ingress sessions can greet the signed-in Home Assistant user from `X-Remote-User-Display-Name` or `X-Remote-User-Name`.
- Outbound `/alert` calls still speak the alert first and do not play the inbound "what can I help you with?" greeting. If the destination number is mapped, the session instructions include that person's name.

## 1.0.7

- Entity search keeps partial multi-word matches, ranks fuller coverage and active states first, and can filter by state such as `on`. Automations rank lower unless the query asks for them.
- Light listings, the household summary, and the startup controllable list omit status/indicator LEDs and combined light groups when the constituent lights are also present. `get_summary` includes real lights that are on.
- Startup context lists room-assigned devices before unassigned helpers so rooms are not crowded out.
- Safe `select.select_option` is allowed for non-security selects. Search and state reads include `options` for `select` and `input_select`. Security, alarm, lock, and garage selects stay blocked.
- `get_service_schema` reads Home Assistant service descriptions and fields so parameterized scripts can be called without a hardcoded catalog. Script calls still honor entity ids inside `service_data`.

## 1.0.6

- OpenAI Realtime sessions use semantic turn detection and near-field noise reduction. Twilio playback is cleared as soon as the caller speaks, and audio queued for the interrupted reply is dropped.
- Entity search matches words across the entity id, friendly name, and area, so "living room light" finds `light.living_room_main_lights`.
- A call preloads a compact list of controllable entities into the session instructions, reused from a short cache, so a request can become one service call. Alarm, lock, and other permanently blocked entities are not listed.
- Optional `log_transcripts` (default off) writes final transcripts and tool calls to the add-on log with secrets redacted. An empty OpenAI transcription model then defaults to `gpt-4o-mini-transcribe`.

## 1.0.5

- Twilio media streams authenticate the stream token from the start event after the WebSocket is accepted.
