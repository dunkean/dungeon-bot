// Types and helpers shared by the multi-phone "table" pipeline UI (docs/TABLE_PIPELINE.md §9, §11, §12).
// Everything coming from the worker/API is treated as optional: the pipeline can be legacy, offline or older.
import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, type Session, type Utterance } from "./api";

/* ---------- tuning schema (packages/contracts/.../table_tuning.py: tuning_schema()) ---------- */
export type TuningValue = string | number | boolean | null;
export type TuningValues = Record<string, TuningValue>;
export type TuningField = {
  key: string;
  type: "select" | "bool" | "int" | "float" | "str";
  options: string[] | null;
  default: TuningValue;
  min: number | null;
  max: number | null;
  label: string;
  help: string;
  unit: string;
  step: number | null;
  live: boolean;
  client: boolean;
};
export type TuningGroup = {
  key: string;
  label: string;
  help: string;
  fields: TuningField[];
};
export type TuningPreset = {
  key: string;
  label: string;
  help: string;
  values: TuningValues;
};
export type TuningSchema = { groups: TuningGroup[]; presets: TuningPreset[] };
export type TuningState = { tuning: TuningValues; defaults_changed?: string[] };
export type TuningUpdate = {
  tuning: TuningValues;
  reconnect: boolean;
  worker: "applied" | "offline" | "error";
};

/* ---------- client-side tuning (browser capture + voice question) ---------- */
export type ClientTuning = {
  capture_echo_cancellation: boolean;
  capture_noise_suppression: boolean;
  capture_auto_gain: boolean;
  rag_voice_max_s: number;
  archive_enabled: boolean;
  archive_audio: boolean;
};
export const DEFAULT_CLIENT_TUNING: ClientTuning = {
  capture_echo_cancellation: false,
  capture_noise_suppression: false,
  capture_auto_gain: false,
  rag_voice_max_s: 15,
  archive_enabled: true,
  archive_audio: true,
};
export function pickClientTuning(source: unknown): ClientTuning {
  const data = (source && typeof source === "object" ? source : {}) as Record<
    string,
    unknown
  >;
  const flag = (key: keyof ClientTuning) =>
    typeof data[key] === "boolean"
      ? (data[key] as boolean)
      : (DEFAULT_CLIENT_TUNING[key] as boolean);
  const max = Number(data.rag_voice_max_s);
  return {
    capture_echo_cancellation: flag("capture_echo_cancellation"),
    capture_noise_suppression: flag("capture_noise_suppression"),
    capture_auto_gain: flag("capture_auto_gain"),
    rag_voice_max_s:
      Number.isFinite(max) && max >= 3 && max <= 30
        ? max
        : DEFAULT_CLIENT_TUNING.rag_voice_max_s,
    archive_enabled: flag("archive_enabled"),
    archive_audio: flag("archive_audio"),
  };
}
export type CaptureConstraints = {
  echoCancellation: boolean;
  noiseSuppression: boolean;
  autoGainControl: boolean;
};
export function captureConstraints(tuning: ClientTuning): CaptureConstraints {
  return {
    echoCancellation: tuning.capture_echo_cancellation,
    noiseSuppression: tuning.capture_noise_suppression,
    autoGainControl: tuning.capture_auto_gain,
  };
}
// Last known constraints, so the voice enrollment (outside a session) matches the live capture.
let lastConstraints: CaptureConstraints = captureConstraints(
  DEFAULT_CLIENT_TUNING,
);
export function getCaptureConstraints(): CaptureConstraints {
  return lastConstraints;
}
export function rememberCaptureConstraints(value: CaptureConstraints) {
  lastConstraints = value;
}
export const clientTuningKey = (sessionId: string) => [
  "table-client-tuning",
  sessionId,
];
/** Client tuning of the session: live value pushed by `table.tuning` events, else what the session exposes
 * (settings.table_tuning_client / settings.table_tuning, if the API provides it), else the GM-only tuning
 * endpoint, else the defaults. */
export function useClientTuning(
  sessionId: string,
  settings: Session["settings"] | undefined,
  canManage: boolean,
): ClientTuning {
  const exposed = settings as Record<string, unknown> | undefined;
  const query = useQuery<ClientTuning>({
    queryKey: clientTuningKey(sessionId),
    queryFn: async () => {
      const fromSession = exposed?.table_tuning_client ?? exposed?.table_tuning;
      if (fromSession) return pickClientTuning(fromSession);
      if (canManage) {
        try {
          return pickClientTuning(
            (await api<TuningState>(`/sessions/${sessionId}/table/tuning`))
              .tuning,
          );
        } catch {
          /* fall through to the defaults */
        }
      }
      return DEFAULT_CLIENT_TUNING;
    },
    enabled: !!settings,
    staleTime: Infinity,
    gcTime: Infinity,
  });
  return query.data ?? DEFAULT_CLIENT_TUNING;
}

/* ---------- worker status (§9) ---------- */
export type PhoneStatus = {
  stream_id: string;
  owner_person_id?: string | null;
  connected?: boolean;
  muted?: boolean;
  level_db?: number | null;
  noise_db?: number | null;
  snr_db?: number | null;
  speech?: boolean;
  lag_ms?: number | null;
  gaps?: number;
  clipping?: number;
};
export type PersonStatus = {
  person_id: string;
  name?: string;
  character?: string | null;
  role?: string;
  calibrated?: string[];
  voiceprint?: boolean;
  activity?: number;
  speaking?: boolean;
};
export type TrackStatus = {
  track_id: string;
  person_id?: string | null;
  start_ms?: number;
  duration_ms?: number;
  best_stream_id?: string;
  alt_stream_ids?: string[];
  overlap?: boolean;
};
export type CalibrationResult = {
  ok?: boolean;
  speech_s?: number;
  best_stream_id?: string | null;
  snr_db?: number | null;
  gains_db?: Record<string, number>;
  voiceprint?: boolean;
  reason?: string | null;
};
export type TableStatus = {
  session_id?: string;
  pipeline?: string;
  uptime_s?: number;
  watermark_ms?: number;
  tuning?: TuningValues;
  reconnect_pending?: boolean;
  phones?: PhoneStatus[];
  people?: PersonStatus[];
  presence?: {
    people?: string[];
    phones?: string[];
    matrix_db?: number[][];
    confidence?: number[][];
  };
  tracks?: TrackStatus[];
  asr?: {
    model?: string;
    compute_type?: string;
    concurrency?: number;
    reloading?: boolean;
    queued?: number;
    running?: number;
    backlog_ms?: number;
    run_ms_p50?: number;
    queue_ms_p50?: number;
    queue_ms_p95?: number;
    rtf_p50?: number;
    jobs?: number;
    dropped_partials?: number;
    dropped_alternatives?: number;
    filtered?: number;
    by_label?: Record<string, number>;
  };
  gpu?: {
    util?: number;
    mem_used_mb?: number;
    mem_total_mb?: number;
    temp_c?: number;
    power_w?: number;
  };
  latency?: {
    speech_end_to_raw_ms_p50?: number;
    speech_end_to_raw_ms_p95?: number;
    raw_to_curated_ms_p50?: number;
    raw_to_curated_ms_p95?: number;
  };
  curation?: {
    mode?: string;
    tier?: string;
    model?: string;
    pending?: number;
    in_flight?: boolean;
    batches?: number;
    items?: number;
    failures?: number;
    input_tokens?: number;
    output_tokens?: number;
    cost_usd?: number;
    cost_usd_per_hour?: number;
    paused_budget?: boolean;
    latency_ms_p50?: number;
    speaker_changes?: number;
    discarded?: number;
    last_error?: string | null;
    summaries?: number;
    summary?: string;
    context_chars?: number;
  };
  counters?: {
    utterances?: number;
    overlaps?: number;
    anonymous?: number;
    by_attribution?: Record<string, number>;
  };
  calibration?: {
    active?: boolean;
    step?: unknown;
    speech_s?: number;
    target_s?: number;
    results?: unknown[];
  };
};

/* ---------- calibration state (GET table/calibration and `table.calibration` events) ---------- */
export type CalibrationStep = {
  person_id: string | null;
  name: string;
  style: string;
  status: string;
  result: CalibrationResult | null;
};
export type CalibrationState = {
  active: boolean;
  index: number;
  steps: CalibrationStep[];
  seconds: number;
  prompt: string;
};
export const calibrationKey = (sessionId: string) => [
  "table-calibration",
  sessionId,
];
/** Accepts the bare state or a wrapper ({calibration} / {state}); never throws. */
export function normalizeCalibration(raw: unknown): CalibrationState {
  let data = (raw && typeof raw === "object" ? raw : {}) as Record<
    string,
    unknown
  >;
  for (const wrapper of ["calibration", "state"]) {
    const inner = data[wrapper];
    if (inner && typeof inner === "object" && !Array.isArray(inner))
      data = inner as Record<string, unknown>;
  }
  const steps = Array.isArray(data.steps)
    ? (data.steps as Record<string, unknown>[]).map((step) => ({
        person_id: typeof step.person_id === "string" ? step.person_id : null,
        name: typeof step.name === "string" ? step.name : "?",
        style: typeof step.style === "string" ? step.style : "player",
        status: typeof step.status === "string" ? step.status : "pending",
        result:
          step.result && typeof step.result === "object"
            ? (step.result as CalibrationResult)
            : null,
      }))
    : [];
  return {
    active: data.active === true,
    index: Number.isFinite(Number(data.index)) ? Number(data.index) : 0,
    steps,
    seconds: Number.isFinite(Number(data.seconds)) ? Number(data.seconds) : 12,
    prompt: typeof data.prompt === "string" ? data.prompt : "",
  };
}
export const STYLE_LABELS: Record<string, string> = {
  player: "voix naturelle",
  character: "voix de ton personnage",
  npc: "voix de tes PNJ",
};
export const STYLE_LABELS_TITLE: Record<string, string> = {
  player: "Voix naturelle",
  character: "Voix du personnage",
  npc: "Voix des PNJ",
};

/* ---------- utterance metadata (workstream E exposes the worker metadata; all optional) ---------- */
export type UtteranceAlternative = {
  stream_id?: string;
  text?: string;
  level_db?: number | null;
  snr_db?: number | null;
  avg_logprob?: number | null;
  no_speech_prob?: number | null;
  filtered?: string | null;
};
export type UtteranceSpeaker = {
  person_id?: string | null;
  probability?: number;
  source?: string;
};
export type UtteranceMeta = {
  pipeline?: string;
  attribution?: string;
  alternatives?: UtteranceAlternative[];
  speakers?: UtteranceSpeaker[];
  timing?: {
    speech_end_lag_ms?: number;
    asr_queue_ms?: number;
    asr_run_ms?: number;
  };
  curation?: {
    model?: string;
    speaker_changed?: boolean;
    discard?: boolean;
    latency_ms?: number;
  };
};
export function utteranceMeta(u: Utterance): UtteranceMeta {
  const meta = (u as { metadata?: unknown }).metadata;
  return meta && typeof meta === "object" ? (meta as UtteranceMeta) : {};
}
export function isDiscarded(u: Utterance): boolean {
  return utteranceMeta(u).curation?.discard === true;
}

/* ---------- small formatting helpers ---------- */
export function decimalsOf(step: number | null | undefined): number {
  if (!step || step >= 1) return 0;
  const text = String(step);
  return text.includes(".") ? text.split(".")[1].length : 0;
}
export function roundTo(value: number, decimals: number): number {
  const factor = 10 ** decimals;
  return Math.round(value * factor) / factor;
}
export function fmtMs(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value))
    return "—";
  return value >= 1000
    ? `${(value / 1000).toFixed(1).replace(".", ",")} s`
    : `${Math.round(value)} ms`;
}
export function fmtNum(
  value: number | null | undefined,
  digits = 0,
  unit = "",
): string {
  if (value === null || value === undefined || !Number.isFinite(value))
    return "—";
  return (
    value.toLocaleString("fr-FR", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    }) + (unit ? ` ${unit}` : "")
  );
}
export function clamp(value: number, low: number, high: number): number {
  return Math.min(high, Math.max(low, value));
}
/** True while the tab is visible (used to stop polling in background tabs). */
export function usePageVisible(): boolean {
  const [visible, setVisible] = useState(
    () => typeof document === "undefined" || !document.hidden,
  );
  useEffect(() => {
    const onChange = () => setVisible(!document.hidden);
    document.addEventListener("visibilitychange", onChange);
    return () => document.removeEventListener("visibilitychange", onChange);
  }, []);
  return visible;
}
