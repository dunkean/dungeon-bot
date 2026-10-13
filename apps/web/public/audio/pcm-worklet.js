import { Resampler } from "./resampler.js";
class PCMProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.resampler = new Resampler(sampleRate);
    this.frame = [];
    this.index = 0;
    this.sourceSamples = 0;
    this.audioOrigin = null;
  }
  process(inputs) {
    const channels = inputs[0];
    if (!channels?.[0]) return true;
    if (this.audioOrigin === null) this.audioOrigin = currentTime;
    const mono = new Float32Array(channels[0].length);
    for (let i = 0; i < mono.length; i++) {
      for (const channel of channels) mono[i] += channel[i] / channels.length;
    }
    this.sourceSamples += mono.length;
    for (const sample of this.resampler.push(mono)) {
      this.frame.push(sample);
      if (this.frame.length === 320) {
        const pcm = new Int16Array(320);
        let power = 0;
        for (let i = 0; i < 320; i++) {
          const x = Math.max(-1, Math.min(1, this.frame[i]));
          pcm[i] = Math.round(x * (x < 0 ? 32768 : 32767));
          power += x * x;
        }
        this.port.postMessage(
          {
            pcm: pcm.buffer,
            sample_index: this.index,
            audio_time: this.audioOrigin + this.index / 16000,
            rms: Math.sqrt(power / 320),
          },
          [pcm.buffer],
        );
        this.index += 320;
        this.frame = [];
      }
    }
    return true;
  }
}
registerProcessor("dungeonbot-pcm", PCMProcessor);
