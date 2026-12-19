ARG BUILD_FROM=python:3.12-slim-bookworm
FROM ${BUILD_FROM}

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt

COPY voicebridge /opt/ha_voice_bridge/voicebridge
COPY run.sh /run.sh
RUN chmod a+x /run.sh

WORKDIR /opt/ha_voice_bridge
CMD ["/run.sh"]
