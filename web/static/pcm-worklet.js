class PCM16Processor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.inputRate = (options.processorOptions && options.processorOptions.inputRate) || sampleRate;
    this.targetRate = 16000;
    this.buffer = [];
    this.chunkSamples = 1600; // 100 ms at 16 kHz
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || !input[0]) return true;
    const channel = input[0];
    const ratio = this.inputRate / this.targetRate;

    if (ratio === 1) {
      for (let i = 0; i < channel.length; i++) {
        this.buffer.push(channel[i]);
      }
    } else {
      for (let pos = 0; pos < channel.length; pos += ratio) {
        const idx = Math.floor(pos);
        const frac = pos - idx;
        const s0 = channel[idx] || 0;
        const s1 = channel[Math.min(idx + 1, channel.length - 1)] || 0;
        this.buffer.push(s0 + (s1 - s0) * frac);
      }
    }

    while (this.buffer.length >= this.chunkSamples) {
      const slice = this.buffer.splice(0, this.chunkSamples);
      const pcm = new Int16Array(slice.length);
      for (let i = 0; i < slice.length; i++) {
        const clamped = Math.max(-1, Math.min(1, slice[i]));
        pcm[i] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
      }
      this.port.postMessage(pcm.buffer, [pcm.buffer]);
    }
    return true;
  }
}

registerProcessor("pcm16-processor", PCM16Processor);
