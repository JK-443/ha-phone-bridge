# Changelog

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
