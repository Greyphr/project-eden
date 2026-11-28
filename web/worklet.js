// Turns microphone audio (browser sample rate, usually 48 kHz) into 16 kHz mono 16-bit PCM, 20 ms per chunk.
class Pcm16k extends AudioWorkletProcessor {
  constructor() {
    super();
    this.ratio = sampleRate / 16000;
    this.buf = [];
    this.pos = 0;
    this.out = [];
  }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    for (let i = 0; i < ch.length; i++) this.buf.push(ch[i]);
    while (this.pos + 1 < this.buf.length) {
      const i = Math.floor(this.pos), f = this.pos - i;
      this.out.push(this.buf[i] * (1 - f) + this.buf[i + 1] * f);
      this.pos += this.ratio;
    }
    const used = Math.floor(this.pos);
    if (used > 0) { this.buf = this.buf.slice(used); this.pos -= used; }
    while (this.out.length >= 320) {
      const chunk = new Int16Array(320);
      for (let k = 0; k < 320; k++) {
        const v = Math.max(-1, Math.min(1, this.out[k]));
        chunk[k] = v < 0 ? v * 0x8000 : v * 0x7fff;
      }
      this.out = this.out.slice(320);
      this.port.postMessage(chunk.buffer, [chunk.buffer]);
    }
    return true;
  }
}
registerProcessor('pcm16k', Pcm16k);
