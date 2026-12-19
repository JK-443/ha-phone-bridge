# Changelog

## 1.0.6

- OpenAI Realtime sessions use semantic turn detection and near-field noise reduction. Twilio playback is cleared as soon as the caller speaks, and audio queued for the interrupted reply is dropped.
- Entity search matches words across the entity id, friendly name, and area, so "living room light" finds `light.living_room_main_lights`.
- A call preloads a compact list of controllable entities into the session instructions, reused from a short cache, so a request can become one service call. Alarm, lock, and other permanently blocked entities are not listed.
- Optional `log_transcripts` (default off) writes final transcripts and tool calls to the add-on log with secrets redacted. An empty OpenAI transcription model then defaults to `gpt-4o-mini-transcribe`.

## 1.0.5

- Twilio media streams authenticate the stream token from the start event after the WebSocket is accepted.
