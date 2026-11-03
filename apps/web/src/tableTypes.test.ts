import { describe, it, expect } from "vitest";
import {
  captureConstraints,
  decimalsOf,
  isDiscarded,
  normalizeCalibration,
  pickClientTuning,
} from "./tableTypes";
import type { Utterance } from "./api";

describe("table tuning helpers", () => {
  it("defaults client tuning to no browser processing and 15 s questions", () => {
    const tuning = pickClientTuning(undefined);
    expect(captureConstraints(tuning)).toEqual({
      echoCancellation: false,
      noiseSuppression: false,
      autoGainControl: false,
    });
    expect(tuning.rag_voice_max_s).toBe(15);
  });
  it("reads client fields and ignores invalid values", () => {
    const tuning = pickClientTuning({
      capture_echo_cancellation: true,
      capture_auto_gain: "yes",
      rag_voice_max_s: 99,
    });
    expect(tuning.capture_echo_cancellation).toBe(true);
    expect(tuning.capture_auto_gain).toBe(false);
    expect(tuning.rag_voice_max_s).toBe(15);
  });
  it("derives decimals from a slider step", () => {
    expect(decimalsOf(0.05)).toBe(2);
    expect(decimalsOf(0.5)).toBe(1);
    expect(decimalsOf(50)).toBe(0);
    expect(decimalsOf(null)).toBe(0);
  });
});

describe("calibration state", () => {
  it("normalizes a table.calibration payload and tolerates garbage", () => {
    const state = normalizeCalibration({
      active: true,
      index: 1,
      seconds: 12,
      prompt: "Lis ce texte",
      steps: [
        {
          person_id: "p1",
          name: "Robin",
          style: "player",
          status: "done",
          result: { ok: true },
        },
        { person_id: "p2", name: "Ana", style: "character", status: "active" },
      ],
    });
    expect(state.active).toBe(true);
    expect(state.steps[1].name).toBe("Ana");
    expect(state.steps[1].result).toBeNull();
    expect(normalizeCalibration(null).steps).toEqual([]);
    expect(normalizeCalibration({ calibration: { active: true } }).active).toBe(
      true,
    );
  });
});

describe("utterance metadata", () => {
  it("flags curated discard lines", () => {
    const base = {
      metadata: { curation: { discard: true } },
    } as unknown as Utterance;
    expect(isDiscarded(base)).toBe(true);
    expect(isDiscarded({} as Utterance)).toBe(false);
  });
});
