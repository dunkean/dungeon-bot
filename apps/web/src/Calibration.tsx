// Calibration round (docs/TABLE_PIPELINE.md §8, §11, §12): GM wizard in the console + banner on every phone.
import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type Session } from "./api";
import {
  calibrationKey,
  clamp,
  fmtNum,
  normalizeCalibration,
  STYLE_LABELS,
  STYLE_LABELS_TITLE,
  type CalibrationState,
  type CalibrationStep,
  type TableStatus,
} from "./tableTypes";
import "./tableConsole.css";

const EMPTY: CalibrationState = {
  active: false,
  index: 0,
  steps: [],
  seconds: 12,
  prompt: "",
};

/** Calibration state: initial GET, then live updates written by useTimeline from `table.calibration` events. */
export function useCalibration(sessionId: string, enabled = true) {
  return useQuery<CalibrationState>({
    queryKey: calibrationKey(sessionId),
    queryFn: async () =>
      normalizeCalibration(
        await api<unknown>(`/sessions/${sessionId}/table/calibration`),
      ),
    enabled,
    staleTime: Infinity,
    retry: false,
  });
}

const isDone = (step: CalibrationStep) =>
  ["done", "ok", "completed", "failed", "skipped"].includes(step.status);
const statusLabel = (step: CalibrationStep) =>
  ({
    pending: "à venir",
    active: "en cours",
    running: "en cours",
    done: "terminé",
    ok: "terminé",
    completed: "terminé",
    failed: "à refaire",
    skipped: "passé",
  })[step.status] || step.status;

function ownPersonId(session: Session): string | null {
  return (
    session.participants.find(
      (p) => p.participant_id === session.own_participant_id,
    )?.person.id ?? null
  );
}

/* ============================== phones: recording notice ============================== */

/** Shown to every participant while the lobby archives the game (tuning archive_enabled). */
export function RecordingNotice({
  enabled,
  audio,
  live,
}: {
  enabled: boolean;
  audio: boolean;
  live: boolean;
}) {
  if (!enabled) return null;
  return (
    <section
      className="recording-notice"
      role="note"
      aria-label="Enregistrement de la partie"
    >
      <span className="rn-dot" aria-hidden="true" />
      <span>
        {live ? "Partie enregistrée" : "Cette partie sera enregistrée"} :{" "}
        {audio ? "le son de chaque téléphone, " : ""}les transcriptions (brutes
        et corrigées) et l’attribution des locuteurs sont conservés sur le PC de
        calcul du MJ pour analyse. Le MJ peut couper l’enregistrement ;
        l’effacement de la partie supprime tout.
      </span>
    </section>
  );
}

/* ============================== phones: banner ============================== */

export function CalibrationBanner({ session }: { session: Session }) {
  const query = useCalibration(session.id);
  const state = query.data ?? EMPTY;
  if (!state.active) return null;
  const step = state.steps[state.index];
  if (!step) return null;
  const mine = !!step.person_id && step.person_id === ownPersonId(session);
  const instruction = STYLE_LABELS[step.style] || step.style;
  return (
    <section
      className={"calibration-banner" + (mine ? " mine" : "")}
      role="status"
      aria-live={mine ? "assertive" : "polite"}
      aria-label="Tour de calibration"
    >
      <div className="cb-step">
        Calibration · {Math.min(state.index + 1, state.steps.length)} /{" "}
        {state.steps.length}
      </div>
      {mine ? (
        <>
          <strong className="cb-title">
            À toi, {step.name} — {instruction}
          </strong>
          {state.prompt && <p className="cb-prompt">{state.prompt}</p>}
          <p className="muted">
            Parle normalement, sans te rapprocher des autres téléphones.
          </p>
        </>
      ) : (
        <strong className="cb-title">Silence, {step.name} se présente</strong>
      )}
    </section>
  );
}

/* ============================== GM wizard ============================== */

type Op = "start" | "next" | "retry" | "skip" | "cancel" | "finish";

export function CalibrationWizard({
  session,
  status,
}: {
  session: Session;
  status: TableStatus | undefined;
}) {
  const client = useQueryClient();
  const query = useCalibration(session.id);
  const state = query.data ?? EMPTY;
  const [busy, setBusy] = useState<Op | null>(null);
  const [error, setError] = useState("");
  const [auto, setAuto] = useState(false);
  const live = status?.calibration;
  const step = state.active ? state.steps[state.index] : undefined;
  const target = live?.target_s || state.seconds;
  const seconds = live?.active ? (live.speech_s ?? 0) : 0;
  const reached = !!step && seconds >= target;
  const lastIndex = state.steps.length - 1;
  const isLast = state.index >= lastIndex;

  async function run(op: Op) {
    setBusy(op);
    setError("");
    try {
      const response = await api<unknown>(
        `/sessions/${session.id}/table/calibration`,
        "POST",
        { op },
      );
      if (response && typeof response === "object")
        client.setQueryData(
          calibrationKey(session.id),
          normalizeCalibration(response),
        );
      await client.invalidateQueries({ queryKey: calibrationKey(session.id) });
    } catch (failure) {
      setError((failure as Error).message);
    } finally {
      setBusy(null);
    }
  }

  // Optional auto-advance, once per step.
  const advancedFor = useRef<string>("");
  useEffect(() => {
    if (!auto || !reached || busy || !step) return;
    const key = `${state.index}:${step.person_id}:${step.style}`;
    if (advancedFor.current === key) return;
    advancedFor.current = key;
    void run(isLast ? "finish" : "next");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [auto, reached, busy, step?.person_id, step?.style, state.index]);

  const finished =
    !state.active && state.steps.length > 0 && state.steps.every(isDone);
  return (
    <section className="tc-calibration" aria-label="Calibration">
      <h3>Calibration (tour de présentation)</h3>
      <p className="muted">
        Chaque personne parle quelques secondes par voix pendant que les
        téléphones écoutent : le modèle apprend qui s’entend où. Tous les micros
        doivent être en capture.
      </p>
      {query.error && (
        <p className="muted">
          État de la calibration indisponible : {(query.error as Error).message}
        </p>
      )}
      {error && (
        <p className="alert" role="alert">
          {error}
        </p>
      )}
      {!state.active && (
        <div className="tc-cal-actions">
          <button
            type="button"
            disabled={busy !== null || session.status !== "LIVE"}
            onClick={() => run("start")}
          >
            {state.steps.length
              ? "Relancer un tour"
              : "Démarrer la calibration"}
          </button>
          {session.status !== "LIVE" && (
            <span className="muted">La partie doit être en cours (LIVE).</span>
          )}
        </div>
      )}
      {state.active && step && (
        <div className="tc-cal-current" aria-live="polite">
          <div className="tc-cal-who">
            <span className="badge tc-badge pending">
              Étape {state.index + 1} / {state.steps.length}
            </span>
            <strong>
              {step.name} — {STYLE_LABELS_TITLE[step.style] || step.style}
            </strong>
          </div>
          {state.prompt && <p className="cb-prompt">{state.prompt}</p>}
          <div className="tc-cal-progress">
            <progress
              max={target}
              value={clamp(seconds, 0, target)}
              aria-label="Secondes de parole mesurées"
            />
            <span>
              {fmtNum(seconds, 1)} / {fmtNum(target, 0)} s de parole
            </span>
          </div>
          {reached && (
            <p className="tc-result" role="status">
              Objectif atteint : vous pouvez passer à la suite.
            </p>
          )}
          <label className="check tc-auto">
            <input
              type="checkbox"
              checked={auto}
              onChange={(event) => setAuto(event.target.checked)}
            />
            Avancer automatiquement dès que l’objectif est atteint
          </label>
          <div className="tc-cal-actions">
            <button
              type="button"
              className={reached ? "" : "subtle"}
              disabled={busy !== null}
              onClick={() => run(isLast ? "finish" : "next")}
            >
              {isLast ? "Terminer" : "Étape suivante"}
            </button>
            <button
              type="button"
              className="subtle"
              disabled={busy !== null}
              onClick={() => run("retry")}
            >
              Refaire cette étape
            </button>
            <button
              type="button"
              className="subtle"
              disabled={busy !== null}
              onClick={() => run("skip")}
            >
              Passer
            </button>
            <button
              type="button"
              className="danger"
              disabled={busy !== null}
              onClick={() => run("cancel")}
            >
              Annuler le tour
            </button>
          </div>
        </div>
      )}
      {finished && (
        <p className="tc-result" role="status">
          Calibration terminée.
        </p>
      )}
      {state.steps.length > 0 && (
        <div className="tc-table-wrap">
          <table className="tc-cal-table">
            <caption className="sr-only">Résultats de la calibration</caption>
            <thead>
              <tr>
                <th scope="col">Personne</th>
                <th scope="col">Voix</th>
                <th scope="col">État</th>
                <th scope="col">Parole</th>
                <th scope="col">SNR</th>
                <th scope="col">Empreinte</th>
              </tr>
            </thead>
            <tbody>
              {state.steps.map((row, index) => (
                <tr
                  key={`${row.person_id}-${row.style}-${index}`}
                  className={
                    state.active && index === state.index ? "current" : ""
                  }
                >
                  <th scope="row">{row.name}</th>
                  <td>{STYLE_LABELS_TITLE[row.style] || row.style}</td>
                  <td>
                    {row.result ? (
                      row.result.ok ? (
                        <span className="tc-ok">✔ ok</span>
                      ) : (
                        <span
                          className="tc-bad"
                          title={row.result.reason || ""}
                        >
                          ✖ {row.result.reason || "échec"}
                        </span>
                      )
                    ) : (
                      statusLabel(row)
                    )}
                  </td>
                  <td>
                    {row.result ? fmtNum(row.result.speech_s, 1, "s") : "—"}
                  </td>
                  <td>
                    {row.result ? fmtNum(row.result.snr_db, 0, "dB") : "—"}
                  </td>
                  <td>
                    {row.result ? (row.result.voiceprint ? "oui" : "non") : "—"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
