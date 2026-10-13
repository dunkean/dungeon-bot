/** Stateful polyphase windowed-sinc filter; capture-rate independent and bounded. */
export class Resampler {
  constructor(sourceRate, targetRate = 16000) {
    this.ratio = sourceRate / targetRate;
    this.half = 32;
    this.position = this.half;
    this.buffer = Array(this.half).fill(0);
    this.phases = [];
    const cutoff = Math.min(0.45, 7200 / sourceRate);
    for (let phase = 0; phase < 128; phase++) {
      const coefficients = [];
      let sum = 0;
      for (let tap = -this.half + 1; tap <= this.half; tap++) {
        const x = tap - phase / 128;
        const sinc =
          Math.abs(x) < 1e-9
            ? 2 * cutoff
            : Math.sin(2 * Math.PI * cutoff * x) / (Math.PI * x);
        const window =
          0.42 +
          0.5 * Math.cos((Math.PI * x) / this.half) +
          0.08 * Math.cos((2 * Math.PI * x) / this.half);
        const value = sinc * window;
        coefficients.push(value);
        sum += value;
      }
      this.phases.push(coefficients.map((v) => v / sum));
    }
  }
  push(input) {
    for (const sample of input) this.buffer.push(sample);
    const output = [];
    while (this.position + this.half < this.buffer.length) {
      const center = Math.floor(this.position);
      const phase = Math.min(127, Math.floor((this.position - center) * 128));
      const kernel = this.phases[phase];
      let sample = 0;
      for (let tap = 0; tap < 64; tap++)
        sample += this.buffer[center - this.half + 1 + tap] * kernel[tap];
      output.push(sample);
      this.position += this.ratio;
    }
    const discard = Math.max(0, Math.floor(this.position) - this.half);
    this.buffer.splice(0, discard);
    this.position -= discard;
    return output;
  }
}
