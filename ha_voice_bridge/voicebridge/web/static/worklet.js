class PcmCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.targetRate = 16000;
    this.ratio = sampleRate / this.targetRate;
    this.cursor = 0;
    this.pending = new Int16Array(320);
    this.count = 0;
  }

  process(inputs) {
    const channel = inputs[0] && inputs[0][0];
    if (!channel || channel.length === 0) {
      return true;
    }
    let cursor = this.cursor;
    while (cursor < channel.length) {
      const index = Math.floor(cursor);
      const fraction = cursor - index;
      const current = channel[index];
      const next = channel[Math.min(index + 1, channel.length - 1)];
      const sample = current + (next - current) * fraction;
      const clamped = Math.max(-1, Math.min(1, sample));
      this.pending[this.count++] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
      if (this.count === this.pending.length) {
        const frame = this.pending;
        this.pending = new Int16Array(320);
        this.count = 0;
        this.port.postMessage(frame.buffer, [frame.buffer]);
      }
      cursor += this.ratio;
    }
    this.cursor = cursor - channel.length;
    return true;
  }
}

registerProcessor("pcm-capture", PcmCapture);
