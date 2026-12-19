# HA Phone Bridge

Self-hosted Home Assistant OS add-on for live, full-duplex voice. A one-tap browser page and two-way Twilio calls (inbound, plus outbound urgent alerts from automations) share one Home Assistant tool layer. The realtime backend is either OpenAI Realtime or Gemini Live, selected in the add-on options.

This repository is the add-on source. It is not a hosted web app. API keys, phone numbers, and household details stay in the add-on configuration.

## Install on Home Assistant OS

Copy the inner `ha_voice_bridge/` directory to `/addons/local/ha_voice_bridge`, then install **HA Phone Bridge** from the local add-on store. Setup for OpenAI, Gemini, Twilio, Cloudflare Tunnel, and alert automations is in [`ha_voice_bridge/DOCS.md`](ha_voice_bridge/DOCS.md). Example `rest_command` and automations are in [`examples/home_assistant.yaml`](examples/home_assistant.yaml).

`repository.yaml` is here so the same tree can be added as an add-on repository. Its `url` is `https://github.com/JK-443/ha-phone-bridge`.

## Layout

- `ha_voice_bridge/` — add-on (`config.yaml`, `Dockerfile`, `run.sh`, `voicebridge/`, `DOCS.md`)
- `tests/` — pytest suite
- `examples/home_assistant.yaml` — alert automations with placeholder numbers

On HAOS the add-on authenticates to `http://supervisor/core/api` with `SUPERVISOR_TOKEN`. For local development, set `HA_URL` and `HA_TOKEN` instead.

## Tests

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
pytest
```

The suite covers the permanent alarm and lock blocks, Twilio signatures and the caller allowlist, caller-name mapping and a one-time pickup greeting, outbound alert allowlisting, alert audio delivery, and voicemail detection, per-call and daily minute caps, G.711 μ-law and resampling, both realtime adapters, and the Home Assistant tool client.
