// Push-to-talk "Question de règle" (docs/TABLE_PIPELINE.md §11, §12): hold to record, release to send.
// Uses its own getUserMedia stream + AudioWorklet (never the table capture) and releases it after use.
import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type Session } from "./api";
import { usePlugins } from "./Plugins";
import { clamp, getCaptureConstraints, useClientTuning } from "./tableTypes";
import type { Seat } from "./TableSeats";
import "./tableConsole.css";

const HOLD_MS = 450; // a press shorter than this switches to "tap to start, tap to stop"
const MIN_SAMPLES = 16000 * 0.4;
const IGNORE_CLICK_MS = 700;

type Phase = "idle" | "starting" | "recording" | "sending" | "done" | "error";
type Answer = {
  id: string;
  status: string;
  result: { answer: string } | null;
};
type Submitted = { question: string; jobIds: string[] };

function asText(value: unknown): string {
  if (typeof value === "string") return value;
  if (value && typeof value === "object") {
    const record = value as Record<string, unknown>;
    for (const key of ["question", "text", "transcript"])
      if (typeof record[key] === "string") return record[key] as string;
  }
  return "";
}
function jobIdsOf(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value
    .map((item) =>
      typeof item === "string"
        ? item
        : item &&
            typeof item === "object" &&
            typeof (item as { id?: unknown }).id === "string"
          ? (item as { id: string }).id
          : "",
    )
    .filter(Boolean);
}

type Recorder = {
  stream: MediaStream;
  context: AudioContext;
  node: AudioWorkletNode;
  chunks: Int16Array[];
  samples: number;
  closed: boolean;
};

export function VoiceQuestion({
  session,
  personId,
  players = [],
  compact = false,
}: {
  session: Session;
  personId?: string;
  players?: Seat[];
  /** Lobby chat: only the push-to-talk button; the answer arrives as a chat message. */
  compact?: boolean;
}) {
  // Shared phone: the player who asks (the answer goes to the lobby and to this phone).
  const [asker, setAsker] = useState<string | null>(null);
  const askerRef = useRef<string | null>(null);
  askerRef.current = asker;
  const asParam = (id: string | null) =>
    id && id !== personId ? `as_person=${encodeURIComponent(id)}` : "";
  const client = useQueryClient();
  const plugins = usePlugins(session.id);
  const knowledgeEnabled = !!plugins.data?.items.some(
    (p) => p.id === "knowledge" && p.enabled,
  );
  const tuning = useClientTuning(
    session.id,
    session.settings,
    session.can_manage,
  );
  const maxSeconds = tuning.rag_voice_max_s;
  const [smart, setSmart] = useState(false);
  const [priv, setPrivate] = useState(false);
  const [phase, setPhase] = useState<Phase>("idle");
  const [seconds, setSeconds] = useState(0);
  const [level, setLevel] = useState(0);
  const [message, setMessage] = useState("");
  const [submitted, setSubmitted] = useState<Submitted | null>(null);
  const recorder = useRef<Recorder | null>(null);
  const phaseRef = useRef<Phase>("idle");
  const press = useRef({ at: 0, toggled: false, down: false, ignoreUp: false });
  const stopWanted = useRef(false);
  const lastInput = useRef(0);
  const ticker = useRef<ReturnType<typeof setInterval> | null>(null);
  const mounted = useRef(true);
  const options = useRef({ smart, priv, maxSeconds });
  options.current = { smart, priv, maxSeconds };
  const setPhaseBoth = (next: Phase) => {
    phaseRef.current = next;
    if (mounted.current) setPhase(next);
  };

  function release() {
    if (ticker.current) clearInterval(ticker.current);
    ticker.current = null;
    const current = recorder.current;
    recorder.current = null;
    if (!current || current.closed) return;
    current.closed = true;
    current.node.port.onmessage = null;
    current.node.disconnect();
    current.stream.getTracks().forEach((track) => track.stop());
    void current.context.close().catch(() => {});
  }
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      release();
    };
  }, []);

  async function begin() {
    if (!["idle", "done", "error"].includes(phaseRef.current)) return;
    setMessage("");
    setSubmitted(null);
    setSeconds(0);
    setLevel(0);
    stopWanted.current = false;
    setPhaseBoth("starting");
    try {
      if (!window.isSecureContext)
        throw new Error("HTTPS requis pour le micro.");
      const base = getCaptureConstraints();
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, ...base },
        video: false,
      });
      const context = new AudioContext();
      let node: AudioWorkletNode;
      try {
        await context.resume();
        await context.audioWorklet.addModule("/audio/pcm-worklet.js");
        node = new AudioWorkletNode(context, "dungeonbot-pcm");
        const source = context.createMediaStreamSource(stream);
        const silent = context.createGain();
        silent.gain.value = 0;
        source.connect(node);
        node.connect(silent);
        silent.connect(context.destination);
      } catch (failure) {
        stream.getTracks().forEach((track) => track.stop());
        void context.close().catch(() => {});
        throw failure;
      }
      const current: Recorder = {
        stream,
        context,
        node,
        chunks: [],
        samples: 0,
        closed: false,
      };
      recorder.current = current;
      const limit = options.current.maxSeconds * 16000;
      node.port.onmessage = ({ data }) => {
        if (current.closed || current.samples >= limit) return;
        const frame = new Int16Array(data.pcm as ArrayBuffer);
        current.chunks.push(frame);
        current.samples += frame.length;
        if (typeof data.rms === "number" && mounted.current) setLevel(data.rms);
        if (current.samples >= limit) void finish();
      };
      if (!mounted.current) {
        release();
        return;
      }
      setPhaseBoth("recording");
      const started = performance.now();
      ticker.current = setInterval(() => {
        if (mounted.current) setSeconds((performance.now() - started) / 1000);
      }, 200);
      if (stopWanted.current) void finish();
    } catch (failure) {
      release();
      const denied =
        failure instanceof DOMException &&
        ["NotAllowedError", "SecurityError"].includes(failure.name);
      setMessage(
        denied
          ? "Micro refusé par le navigateur : autorisez-le pour poser une question."
          : (failure as Error).message || "Micro indisponible.",
      );
      setPhaseBoth("error");
    }
  }

  async function finish() {
    if (phaseRef.current === "starting") {
      stopWanted.current = true; // sent as soon as the stream is ready
      return;
    }
    if (phaseRef.current !== "recording") return;
    const current = recorder.current;
    if (!current) return;
    const chunks = current.chunks;
    const total = current.samples;
    release();
    if (total < MIN_SAMPLES) {
      setMessage("Trop court : maintenez le bouton pendant que vous parlez.");
      setPhaseBoth("error");
      return;
    }
    const pcm = new Int16Array(total);
    let offset = 0;
    for (const chunk of chunks) {
      pcm.set(chunk, offset);
      offset += chunk.length;
    }
    setPhaseBoth("sending");
    setMessage("Transcription…");
    try {
      const { smart: deep, priv: isPrivate } = options.current;
      const as = asParam(askerRef.current);
      const response = await api<Record<string, unknown>>(
        `/sessions/${session.id}/knowledge/voice-question?model=${deep ? "smart" : "fast"}&private=${isPrivate}${as ? "&" + as : ""}`,
        "POST",
        pcm.buffer as ArrayBuffer,
      );
      if (!mounted.current) return;
      const question = asText(response?.question);
      setSubmitted({ question, jobIds: jobIdsOf(response?.jobs) });
      setMessage("");
      setPhaseBoth("done");
      void client.invalidateQueries({ queryKey: ["knowledge", session.id] });
      void client.invalidateQueries({
        queryKey: ["private-questions", session.id],
      });
    } catch (failure) {
      if (!mounted.current) return;
      setMessage((failure as Error).message);
      setPhaseBoth("error");
    }
  }

  useEffect(() => {
    if (!compact || phase !== "done") return;
    const timer = setTimeout(() => setPhaseBoth("idle"), 5000);
    return () => clearTimeout(timer);
  }, [compact, phase]);

  /* --- pointer / keyboard handling: hold to talk, or tap to start and tap to stop --- */
  const busy = phase === "sending" || !knowledgeEnabled;
  function onPointerDown(event: React.PointerEvent<HTMLButtonElement>) {
    if (busy || (event.pointerType === "mouse" && event.button !== 0)) return;
    lastInput.current = performance.now();
    event.currentTarget.setPointerCapture?.(event.pointerId);
    press.current.down = true;
    if (phaseRef.current === "recording" || press.current.toggled) {
      // second tap of the toggle mode: stop and send
      press.current.toggled = false;
      press.current.ignoreUp = true;
      void finish();
      return;
    }
    press.current.at = performance.now();
    press.current.ignoreUp = false;
    void begin();
  }
  function onPointerUp() {
    lastInput.current = performance.now();
    const state = press.current;
    if (!state.down) return;
    state.down = false;
    if (state.ignoreUp) {
      state.ignoreUp = false;
      return;
    }
    if (performance.now() - state.at >= HOLD_MS) {
      void finish(); // released after a hold: send
    } else {
      state.toggled = true; // short tap: keep recording until the next tap
    }
  }
  function onKeyDown(event: React.KeyboardEvent<HTMLButtonElement>) {
    if (event.key !== " " && event.key !== "Enter") return;
    event.preventDefault();
    if (event.repeat || busy) return;
    lastInput.current = performance.now();
    if (phaseRef.current === "recording") void finish();
    else void begin();
  }
  function onKeyUp(event: React.KeyboardEvent<HTMLButtonElement>) {
    if (event.key === " " || event.key === "Enter") event.preventDefault();
  }
  function onClick() {
    // Assistive technologies dispatch a bare click (no pointer / key events before it).
    if (busy || performance.now() - lastInput.current < IGNORE_CLICK_MS) return;
    if (phaseRef.current === "recording") void finish();
    else void begin();
  }

  // Poll the answer of the created job(s) while waiting (public list or the caller's private list).
  const waiting = phase === "done" && !!submitted?.jobIds.length && !compact;
  const answers = useQuery({
    queryKey: [
      "voice-question-answer",
      session.id,
      submitted?.jobIds.join(","),
    ],
    queryFn: async () => {
      const as = asParam(askerRef.current);
      const path = priv
        ? `/sessions/${session.id}/knowledge/private-questions${as ? "?" + as : ""}`
        : `/sessions/${session.id}/knowledge`;
      const data = await api<{ items: Answer[] }>(path);
      return data.items.filter((item) => submitted!.jobIds.includes(item.id));
    },
    enabled: waiting,
    refetchInterval: (query) => {
      const items = query.state.data;
      return items?.length &&
        items.every((item) => !["queued", "running"].includes(item.status))
        ? false
        : 2000;
    },
    retry: false,
  });
  const answer = answers.data?.find((item) => item.result?.answer);

  if (!knowledgeEnabled || !session.knowledge_base_id) return null;
  const recording = phase === "recording" || phase === "starting";
  const remaining = Math.max(0, maxSeconds - seconds);
  if (compact)
    return (
      <div className="vq-compact" aria-label="Question de règle à la voix">
        <button
          type="button"
          className={"vq-button" + (recording ? " recording" : "")}
          disabled={busy}
          aria-pressed={recording}
          title="Question de règle : maintenir pour parler (ou toucher pour démarrer, toucher pour envoyer)"
          aria-label={
            recording
              ? "Envoyer la question de règle"
              : "Question de règle : maintenir pour parler, ou toucher pour démarrer"
          }
          onPointerDown={onPointerDown}
          onPointerUp={onPointerUp}
          onPointerCancel={onPointerUp}
          onContextMenu={(event) => event.preventDefault()}
          onKeyDown={onKeyDown}
          onKeyUp={onKeyUp}
          onClick={onClick}
        >
          <span className="vq-icon" aria-hidden="true">
            {recording ? "●" : "📖"}
          </span>
          <span className="vq-label">
            {phase === "starting"
              ? "…"
              : phase === "recording"
                ? `${Math.ceil(remaining)} s`
                : phase === "sending"
                  ? "Envoi…"
                  : "Règle ?"}
          </span>
        </button>
        <div role="status" aria-live="polite">
          {message && (
            <p
              className={"vq-compact-msg" + (phase === "error" ? " alert" : "")}
            >
              {message}
            </p>
          )}
          {phase === "done" && (
            <p className="vq-compact-msg">
              Question envoyée : la réponse arrive dans le chat.
            </p>
          )}
        </div>
      </div>
    );
  return (
    <section
      className="voice-question"
      aria-label="Question de règle à la voix"
    >
      {players.length > 1 && (
        <div
          className="vq-askers"
          role="radiogroup"
          aria-label="Qui pose la question ?"
        >
          {players.map((p) => {
            const id = p.person_id || "";
            const selected = (asker || personId) === id;
            return (
              <button
                key={p.id}
                type="button"
                role="radio"
                aria-checked={selected}
                className={selected ? "" : "subtle"}
                disabled={recording || phase === "sending"}
                onClick={() => setAsker(id)}
              >
                {p.player}
                {p.character ? ` (${p.character})` : ""}
              </button>
            );
          })}
        </div>
      )}
      <div className="vq-row">
        <button
          type="button"
          className={"vq-button" + (recording ? " recording" : "")}
          disabled={busy}
          aria-pressed={recording}
          aria-label={
            recording
              ? "Envoyer la question de règle"
              : "Question de règle : maintenir pour parler, ou toucher pour démarrer"
          }
          onPointerDown={onPointerDown}
          onPointerUp={onPointerUp}
          onPointerCancel={onPointerUp}
          onContextMenu={(event) => event.preventDefault()}
          onKeyDown={onKeyDown}
          onKeyUp={onKeyUp}
          onClick={onClick}
        >
          <span className="vq-icon" aria-hidden="true">
            {recording ? "●" : "🎙"}
          </span>
          {phase === "starting"
            ? "Ouverture du micro…"
            : phase === "recording"
              ? `Relâcher pour envoyer · ${Math.ceil(remaining)} s`
              : phase === "sending"
                ? "Envoi…"
                : "Question de règle"}
        </button>
        <label className="vq-toggle">
          <input
            type="checkbox"
            checked={smart}
            disabled={recording || phase === "sending"}
            onChange={(event) => setSmart(event.target.checked)}
          />
          Réponse approfondie (Sonnet)
        </label>
        <label className="vq-toggle">
          <input
            type="checkbox"
            checked={priv}
            disabled={recording || phase === "sending"}
            onChange={(event) => setPrivate(event.target.checked)}
          />
          Privée
        </label>
      </div>
      {phase === "recording" && (
        <div className="vq-live" aria-hidden="true">
          <progress max={maxSeconds} value={clamp(seconds, 0, maxSeconds)} />
          <meter min={0} max={0.3} value={level} />
        </div>
      )}
      {phase === "idle" && (
        <p className="muted">
          Maintenez le bouton et posez votre question ({maxSeconds} s max) ; ou
          touchez-le une fois pour démarrer et une fois pour envoyer.
        </p>
      )}
      <div role="status" aria-live="polite">
        {message && (
          <p className={phase === "error" ? "alert" : "muted"}>{message}</p>
        )}
        {phase === "done" && submitted && (
          <div className="vq-result">
            <p>
              <strong>Question comprise :</strong>{" "}
              {submitted.question
                ? `« ${submitted.question} »`
                : "(texte non renvoyé)"}
            </p>
            {answer?.result ? (
              <p className="knowledge-answer">{answer.result.answer}</p>
            ) : (
              <p className="muted">
                {waiting ? "Recherche de la réponse… " : ""}
                La réponse apparaîtra dans le panneau « Règles et lore »
                {priv ? " (réponse privée : vue par vous et le MD)" : ""}.
              </p>
            )}
          </div>
        )}
      </div>
    </section>
  );
}
