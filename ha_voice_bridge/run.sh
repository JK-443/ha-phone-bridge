#!/bin/sh
set -eu

cd /opt/ha_voice_bridge
export PYTHONUNBUFFERED=1
if [ -n "${PYTHONPATH:-}" ]; then
  export PYTHONPATH="/opt/ha_voice_bridge:${PYTHONPATH}"
else
  export PYTHONPATH="/opt/ha_voice_bridge"
fi

exec python3 -m voicebridge
