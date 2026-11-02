import { describe, it, expect, vi } from "vitest";
import { Resampler } from "../public/audio/resampler.js";
import { encodePacket, Microphone } from "./audio";
import { applyEvent } from "./timeline";
import type { Event, Utterance } from "./api";
function tone(frequency: number, rate: number) {
  return Float32Array.from(
    { length: rate },
    (_, i) => Math.sin((2 * Math.PI * frequency * i) / rate) * 0.5,
  );
}
function resample(input: Float32Array, rate: number) {
  const r = new Resampler(rate);
  const result: number[] = [];
  for (let i = 0; i < input.length; i += 128)
    result.push(...r.push(input.slice(i, i + 128)));
  return result;
}
function rms(values: number[]) {
  return Math.sqrt(
    values.slice(200).reduce((s, v) => s + v * v, 0) / (values.length - 200),
  );
}
describe("capture audio", () => {
  it("pauses only this microphone and preserves mute across a session resume", async () => {
    vi.stubGlobal("WebSocket", { OPEN: 1 });
    try {
      const listener = vi.fn();
      const mic = new Microphone(listener);
      const send = vi.fn();
      const track = { enabled: true };
      mic.media = { getAudioTracks: () => [track] } as unknown as MediaStream;
      mic.socket = { readyState: 1, send } as unknown as WebSocket;
      mic.sessionId = "session";
      mic.deviceId = "device";
      mic.enabled = true;
      mic.setMuted(true);
      expect(track.enabled).toBe(false);
      expect(mic.state.muted).toBe(true);
      await mic.connect("session", "device");
      expect(JSON.parse(send.mock.calls.at(-1)![0])).toEqual({ type: "mute" });
      expect(mic.state.status).toBe("Mon enregistrement en pause");
      mic.setMuted(false);
      expect(track.enabled).toBe(true);
      expect(mic.needsAlignment).toBe(true);
      expect(JSON.parse(send.mock.calls.at(-1)![0])).toEqual({
        type: "unmute",
      });
    } finally {
      vi.unstubAllGlobals();
    }
  });
  it.each([44100, 48000, 16000])(
    "resamples %i Hz with stable count",
    (rate) => {
      const result = resample(tone(1000, rate), rate);
      expect(result.length).toBeGreaterThan(15960);
      expect(result.length).toBeLessThanOrEqual(16000);
      expect(rms(result)).toBeCloseTo(0.35355, 2);
    },
  );
  it("rejects aliasing of a 12kHz input above output Nyquist", () => {
    const speech = rms(resample(tone(1000, 48000), 48000));
    const alias = rms(resample(tone(12000, 48000), 48000));
    expect(20 * Math.log10(alias / speech)).toBeLessThan(-40);
  });
  it("encodes uint64 sample position and PCM16", () => {
    const packet = encodePacket(123, 2 ** 40, new ArrayBuffer(640));
    const v = new DataView(packet);
    expect(new TextDecoder().decode(packet.slice(0, 4))).toBe("DBOT");
    expect(v.getUint32(6, true)).toBe(123);
    expect(v.getBigUint64(10, true)).toBe(BigInt(2 ** 40));
    expect(packet.byteLength).toBe(658);
  });
});
it("revises one stable row and ignores obsolete events", () => {
  const a = {
    utterance_id: "u",
    start_ms: 0,
    revision: 2,
    text: "final",
  } as Utterance;
  const stale = {
    payload: { utterance: { ...a, revision: 1, text: "partial" } },
  } as Event;
  expect(applyEvent([a], stale)).toEqual([a]);
  const corrected = {
    payload: { utterance: { ...a, revision: 3, text: "correction" } },
  } as Event;
  expect(applyEvent([a], corrected)).toHaveLength(1);
  expect(applyEvent([a], corrected)[0].text).toBe("correction");
});
