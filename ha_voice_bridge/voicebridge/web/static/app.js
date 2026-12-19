(function () {
  const talk = document.getElementById("talk");
  const talkLabel = document.getElementById("talk-label");
  const mute = document.getElementById("mute");
  const status = document.getElementById("status");
  const led = document.getElementById("led");
  const providerName = document.getElementById("provider-name");
  const providerModel = document.getElementById("provider-model");
  const error = document.getElementById("error");
  const lines = document.getElementById("lines");
  const baseHref = document.querySelector("base") ? document.querySelector("base").href : window.location.href;

  let socket = null;
  let audioContext = null;
  let mediaStream = null;
  let workletNode = null;
  let processor = null;
  let muted = false;
  let ready = false;
  let outputRate = 24000;
  let nextTime = 0;
  const sources = [];
  const live = { user: "", assistant: "" };
  let speakTimer = 0;

  function absUrl(path) {
    return new URL(path, baseHref);
  }

  function setStatus(text, mode) {
    status.textContent = text;
    led.className = "led " + (mode || "idle");
  }

  function setError(text) {
    error.textContent = text || "";
  }

  function setProvider(name, model) {
    providerName.textContent = name || "Voice";
    providerModel.textContent = model || "";
  }

  function renderLine(role, text, provisional) {
    const node = document.createElement("p");
    node.className = role + (provisional ? " provisional" : "");
    const who = document.createElement("span");
    who.className = "who";
    who.textContent = role === "user" ? "You" : "Assistant";
    node.appendChild(who);
    node.appendChild(document.createTextNode(text));
    return node;
  }

  const committed = [];

  function paint() {
    lines.replaceChildren();
    committed.forEach(function (item) {
      lines.appendChild(renderLine(item.role, item.text, false));
    });
    ["user", "assistant"].forEach(function (role) {
      if (live[role]) {
        lines.appendChild(renderLine(role, live[role], true));
      }
    });
    lines.scrollTop = lines.scrollHeight;
  }

  function onTranscript(role, text, final) {
    if (!text) return;
    const key = role === "user" ? "user" : "assistant";
    if (!final) {
      live[key] += text;
      paint();
      return;
    }
    if (!live[key] || text.length >= live[key].length) {
      live[key] = text;
    } else if (!text.startsWith(live[key])) {
      live[key] += text;
    }
    committed.push({ role: key, text: live[key] });
    live[key] = "";
    paint();
  }

  function stopPlayback() {
    sources.forEach(function (source) {
      try { source.stop(); } catch (err) { /* already stopped */ }
    });
    sources.length = 0;
    nextTime = 0;
    if (audioContext) {
      setStatus(muted ? "Muted" : "Listening", "live");
    }
  }

  function playPcm(buffer) {
    if (!audioContext || !buffer || buffer.byteLength < 2 || buffer.byteLength % 2 !== 0) return;
    const samples = new Int16Array(buffer);
    const floats = new Float32Array(samples.length);
    for (let index = 0; index < samples.length; index += 1) {
      floats[index] = samples[index] / 32768;
    }
    const audioBuffer = audioContext.createBuffer(1, floats.length, outputRate);
    audioBuffer.copyToChannel(floats, 0);
    const source = audioContext.createBufferSource();
    source.buffer = audioBuffer;
    source.connect(audioContext.destination);
    const now = audioContext.currentTime;
    const startAt = Math.max(now + 0.03, nextTime);
    source.start(startAt);
    nextTime = startAt + audioBuffer.duration;
    sources.push(source);
    source.onended = function () {
      const at = sources.indexOf(source);
      if (at >= 0) sources.splice(at, 1);
    };
    setStatus("Speaking", "speak");
    window.clearTimeout(speakTimer);
    speakTimer = window.setTimeout(function () {
      if (socket && socket.readyState === WebSocket.OPEN && sources.length === 0) {
        setStatus(muted ? "Muted" : "Listening", "live");
      }
    }, Math.max(200, audioBuffer.duration * 1000));
  }

  function sendMute() {
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ type: "mute", muted: muted }));
    }
  }

  async function capture(context) {
    const source = context.createMediaStreamSource(mediaStream);
    const workletUrl = absUrl("static/worklet.js").href;
    try {
      await context.audioWorklet.addModule(workletUrl);
      workletNode = new AudioWorkletNode(context, "pcm-capture");
      workletNode.port.onmessage = function (event) {
        if (!ready || muted || !socket || socket.readyState !== WebSocket.OPEN) return;
        socket.send(event.data);
      };
      source.connect(workletNode);
      return;
    } catch (err) {
      const processorNode = context.createScriptProcessor(2048, 1, 1);
      const ratio = context.sampleRate / 16000;
      let cursor = 0;
      const pending = [];
      processorNode.onaudioprocess = function (event) {
        if (!ready || muted || !socket || socket.readyState !== WebSocket.OPEN) return;
        const channel = event.inputBuffer.getChannelData(0);
        let position = cursor;
        while (position < channel.length) {
          const index = Math.floor(position);
          const fraction = position - index;
          const current = channel[index];
          const next = channel[Math.min(index + 1, channel.length - 1)];
          const sample = Math.max(-1, Math.min(1, current + (next - current) * fraction));
          pending.push(sample < 0 ? sample * 0x8000 : sample * 0x7fff);
          position += ratio;
        }
        cursor = position - channel.length;
        while (pending.length >= 320) {
          const frame = new Int16Array(pending.splice(0, 320));
          socket.send(frame.buffer);
        }
      };
      const gain = context.createGain();
      gain.gain.value = 0;
      source.connect(processorNode);
      processorNode.connect(gain);
      gain.connect(context.destination);
      processor = processorNode;
    }
  }

  function resetCall(message) {
    ready = false;
    muted = false;
    mute.disabled = true;
    mute.setAttribute("aria-pressed", "false");
    mute.textContent = "Mute";
    talk.disabled = false;
    talk.setAttribute("aria-pressed", "false");
    talkLabel.textContent = "Tap to talk";
    stopPlayback();
    if (mediaStream) {
      mediaStream.getTracks().forEach(function (track) { track.stop(); });
      mediaStream = null;
    }
    if (workletNode) {
      workletNode.disconnect();
      workletNode = null;
    }
    if (processor) {
      processor.disconnect();
      processor = null;
    }
    if (socket) {
      socket.onclose = null;
      try { socket.close(); } catch (err) { /* already closed */ }
      socket = null;
    }
    setStatus(message || "Ready", "idle");
  }

  async function startCall() {
    setError("");
    talk.disabled = true;
    talkLabel.textContent = "Connecting";
    setStatus("Connecting", "live");
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    audioContext = audioContext || new AudioCtx();
    const resumed = audioContext.resume();
    let streamRequest;
    try {
      streamRequest = navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
        video: false,
      });
    } catch (err) {
      resetCall("Ready");
      setError("Microphone permission is required.");
      return;
    }
    try {
      await resumed;
      mediaStream = await streamRequest;
    } catch (err) {
      resetCall("Ready");
      setError("Microphone permission is required.");
      return;
    }
    const wsUrl = absUrl("voice/stream");
    wsUrl.protocol = wsUrl.protocol === "https:" ? "wss:" : "ws:";
    socket = new WebSocket(wsUrl);
    socket.binaryType = "arraybuffer";
    socket.onmessage = function (event) {
      if (typeof event.data !== "string") {
        playPcm(event.data);
        return;
      }
      let payload;
      try { payload = JSON.parse(event.data); } catch (err) { return; }
      if (payload.type === "ready") {
        ready = true;
        outputRate = payload.outputRate || 24000;
        const name = payload.provider === "gemini" ? "Gemini" : "OpenAI";
        setProvider(name, payload.model || "");
        mute.disabled = false;
        talk.disabled = false;
        talk.setAttribute("aria-pressed", "true");
        talkLabel.textContent = "End call";
        setStatus("Listening", "live");
      } else if (payload.type === "transcript") {
        onTranscript(payload.role, payload.text, !!payload.final);
      } else if (payload.type === "barge_in") {
        stopPlayback();
      } else if (payload.type === "error") {
        setError(payload.message || "Voice error");
      } else if (payload.type === "ended") {
        resetCall(payload.reason === "duration_cap" ? "Time limit reached" : "Call ended");
      }
    };
    socket.onerror = function () {
      setError("The voice connection failed.");
    };
    socket.onclose = function () {
      if (talk.getAttribute("aria-pressed") === "true") {
        resetCall("Call ended");
      }
    };
    await new Promise(function (resolve, reject) {
      socket.onopen = resolve;
      socket.addEventListener("error", function () { reject(new Error("socket")); }, { once: true });
    }).catch(function () {
      resetCall("Ready");
      setError("The voice connection failed.");
    });
    if (!socket || socket.readyState !== WebSocket.OPEN) return;
    try {
      await capture(audioContext);
    } catch (err) {
      resetCall("Ready");
      setError("This browser could not start microphone capture.");
    }
  }

  async function endCall() {
    if (socket && socket.readyState === WebSocket.OPEN) {
      try { socket.send(JSON.stringify({ type: "stop" })); } catch (err) { /* closing */ }
    }
    resetCall("Ready");
  }

  talk.addEventListener("click", function () {
    if (talk.getAttribute("aria-pressed") === "true") {
      endCall();
      return;
    }
    startCall();
  });

  mute.addEventListener("click", function () {
    muted = !muted;
    mute.setAttribute("aria-pressed", muted ? "true" : "false");
    mute.textContent = muted ? "Muted" : "Mute";
    setStatus(muted ? "Muted" : "Listening", "live");
    sendMute();
  });

  fetch(absUrl("api/health"))
    .then(function (response) { return response.json(); })
    .then(function (body) {
      const name = body.provider === "gemini" ? "Gemini" : "OpenAI";
      setProvider(name, body.model || "");
    })
    .catch(function () {
      setProvider("Offline", "");
    });
})();
