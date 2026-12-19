ARG BUILD_FROM
FROM ${BUILD_FROM}

# Home Assistant builds this once per architecture from its Alpine base image.
COPY requirements.txt /tmp/requirements.txt
RUN apk add --no-cache python3 py3-pip libstdc++ \
    && pip3 install --no-cache-dir --break-system-packages -r /tmp/requirements.txt \
    && rm -rf /root/.cache /tmp/requirements.txt

COPY voicebridge /opt/ha_voice_bridge/voicebridge
COPY run.sh /run.sh
RUN chmod a+x /run.sh

WORKDIR /opt/ha_voice_bridge
CMD ["/run.sh"]
