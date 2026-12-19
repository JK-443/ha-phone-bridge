# Hardcoded so Supervisor cannot swap the base. It passes
# --build-arg BUILD_FROM=ghcr.io/home-assistant/base:latest (Alpine, no pip),
# which overrides any ARG BUILD_FROM default. python:3.12-slim-bookworm is
# multi-arch (linux/amd64 and linux/arm64) and ships pip plus manylinux wheels.
FROM python:3.12-slim-bookworm

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt

COPY voicebridge /opt/ha_voice_bridge/voicebridge
COPY run.sh /run.sh
RUN chmod a+x /run.sh

WORKDIR /opt/ha_voice_bridge
CMD ["/run.sh"]
