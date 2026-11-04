// Simple table screen (default for table-link lobbies): one screen, few buttons.
// Organiser: start / pause / stop, QR code, who is ready. Everybody: this phone's players, the
// microphone, the "rule question" button and the questions / answers of the table.
import { lazy, Suspense, useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type Session } from "./api";
import { useSeats, type Seat } from "./TableSeats";
import { tableLinkKey } from "./TableJoin";
import { VoiceQuestion } from "./VoiceQuestion";

const QRCodeSVG = lazy(() =>
  import("qrcode.react").then((module) => ({ default: module.QRCodeSVG })),
);

type Job = {
  id: string;
  question: string;
  asker?: string | null;
  status: string;
  result: { answer: string } | null;
  failure: string | null;
};

const STATUS: Record<string, string> = {
  DRAFT: "En préparation",
  READY: "Prête à démarrer",
  LIVE: "● Enregistrement en cours",
  PAUSED: "En pause",
  STOPPING: "Finalisation…",
  ENDED: "Terminée",
};

export function SimpleTable({
  session: s,
  personId,
  gpuReady,
  players,
  capture,
  micOn,
  muted,
  onMic,
  onMute,
  onFull,
}: {
  session: Session;
  personId: string;
  gpuReady: boolean;
  players: Seat[];
  capture: { status: string; level: number; warning: string | null };
  micOn: boolean;
  muted: boolean;
  onMic: () => Promise<void>;
  onMute: () => void;
  onFull: () => void;
}) {
  const client = useQueryClient();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [link, setLink] = useState<string | null>(() => {
    const token = localStorage.getItem(tableLinkKey(s.id));
    return token ? `${location.origin}/t#${token}` : null;
  });
  const [showQR, setShowQR] = useState(false);
  const seats = useSeats(s.id, s.can_manage);
  const ended = ["STOPPING", "ENDED"].includes(s.status);

  useEffect(() => {
    if (!s.can_manage || ended) return;
    api<{ url: string }>(`/sessions/${s.id}/seat-link`, "POST")
      .then((reply) => setLink(reply.url))
      .catch(() => {});
  }, [s.id, s.can_manage, ended]);

  const jobs = useQuery({
    queryKey: ["simple-questions", s.id],
    queryFn: () => api<{ items: Job[] }>(`/sessions/${s.id}/knowledge`),
    refetchInterval: 3000,
    enabled: !!s.knowledge_base_id,
  });

  async function run(fn: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await fn();
      await client.invalidateQueries({ queryKey: ["session", s.id] });
    } catch (failure) {
      setError((failure as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const transition = (action: string) =>
    run(() => api(`/sessions/${s.id}/${action}`, "POST"));

  async function start() {
    // One click: make this phone's microphone ready if needed, then start.
    await run(async () => {
      if (s.status === "DRAFT") await api(`/sessions/${s.id}/ready`, "POST");
      if (!micOn && players.length) await onMic();
      try {
        await api(`/sessions/${s.id}/start`, "POST");
      } catch (failure) {
        const text = (failure as Error).message;
        if (/microphone/i.test(text))
          throw new Error(
            "Aucun micro actif : sur au moins un téléphone, touchez « Activer le micro ».",
          );
        throw failure;
      }
    });
  }

  const seated = players.some((p) => p.person_id === personId);
  const allSeats = seats.data?.seats || [];
  const items = (jobs.data?.items || []).slice(0, 8);

  return (
    <div className="simple-table">
      <header className="st-head">
        <h1>{s.title}</h1>
        <p className={"st-status " + s.status.toLowerCase()}>
          {STATUS[s.status] || s.status}
          {!gpuReady && !ended && " · calcul (PC) non connecté"}
        </p>
      </header>

      {error && (
        <p className="alert" role="alert">
          {error}
        </p>
      )}

      {s.can_manage && !ended && (
        <section className="panel st-controls" aria-label="Partie">
          {["DRAFT", "READY"].includes(s.status) && (
            <button className="st-big" disabled={busy || !gpuReady} onClick={start}>
              ▶ Lancer la partie
            </button>
          )}
          {s.status === "LIVE" && (
            <button className="st-big" disabled={busy} onClick={() => transition("pause")}>
              ⏸ Pause
            </button>
          )}
          {s.status === "PAUSED" && (
            <button className="st-big" disabled={busy || !gpuReady} onClick={() => transition("resume")}>
              ▶ Reprendre
            </button>
          )}
          {["LIVE", "PAUSED"].includes(s.status) && (
            <button
              className="danger"
              disabled={busy}
              onClick={() => confirm("Terminer la partie ?") && transition("stop")}
            >
              Terminer
            </button>
          )}
          <div className="st-seats">
            <strong>
              À la table : {allSeats.filter((x) => x.voice_enrolled).length}/{allSeats.length} prêts
            </strong>
            <ul>
              {allSeats.map((x) => (
                <li key={x.id}>
                  {x.player}
                  {x.character ? ` (${x.character})` : ""}{" "}
                  <span className={x.voice_enrolled ? "badge" : "muted"}>
                    {x.voice_enrolled ? "✓ voix" : x.claimed ? "voix à faire" : "pas encore là"}
                  </span>
                </li>
              ))}
              {!allSeats.length && <li className="muted">Personne encore. Faites scanner le QR code.</li>}
            </ul>
          </div>
          {link && (
            <button className="subtle" onClick={() => setShowQR(!showQR)}>
              {showQR ? "Cacher le QR code" : "Montrer le QR code de la table"}
            </button>
          )}
          {showQR && link && (
            <div className="st-qr">
              <Suspense fallback={<p>QR code…</p>}>
                <QRCodeSVG value={link} size={280} includeMargin />
              </Suspense>
              <code>{link}</code>
            </div>
          )}
        </section>
      )}

      <section className="panel st-phone" aria-label="Ce téléphone">
        <h2>Sur ce téléphone</h2>
        {players.length ? (
          <ul>
            {players.map((p) => (
              <li key={p.id}>
                <strong>{p.player}</strong>
                {p.character ? ` · ${p.character}` : ""}{" "}
                <span className={p.voice_enrolled ? "badge" : "muted"}>
                  {p.voice_enrolled ? "✓ voix" : "voix à faire"}
                </span>
              </li>
            ))}
          </ul>
        ) : (
          <p className="muted">Personne n’est encore inscrit sur ce téléphone.</p>
        )}
        {link && !ended && (
          <button
            className={seated ? "subtle" : ""}
            onClick={() => {
              location.href = link;
            }}
          >
            {seated || players.length
              ? "+ Ajouter un joueur sur ce téléphone"
              : "Je joue aussi : prendre ma place (nom, perso, voix)"}
          </button>
        )}
        {!ended && players.length > 0 && (
          <div className="st-mic">
            <p>
              Micro : <strong>{muted ? "en pause" : capture.status}</strong>
            </p>
            {micOn && !muted && <meter min={0} max={0.3} value={capture.level} />}
            {!micOn ? (
              <button onClick={() => run(onMic)} disabled={busy}>
                🎤 Activer le micro
              </button>
            ) : (
              <button className="subtle" onClick={onMute}>
                {muted ? "▶ Reprendre mon micro" : "⏸ Mettre mon micro en pause"}
              </button>
            )}
            {capture.warning && <p className="muted">{capture.warning}</p>}
            <p className="muted">Écran allumé, page ouverte, téléphone posé à 30-50 cm.</p>
          </div>
        )}
      </section>

      {s.own_participant_id && !ended && (
        <section className="panel st-question" aria-label="Question de règle">
          <VoiceQuestion session={s} personId={personId} players={players} />
          {!s.knowledge_base_id && <p className="muted">Aucune base de règles sur ce lobby.</p>}
        </section>
      )}

      {items.length > 0 && (
        <section className="panel st-answers" aria-label="Questions de règles">
          <h2>Questions de règles</h2>
          {items.map((job) => (
            <article key={job.id}>
              <p className="st-q">
                <strong>{job.asker || "Question"}</strong> : {job.question}
              </p>
              <p className="st-a">
                {job.result?.answer ||
                  (["queued", "running"].includes(job.status)
                    ? "… réponse en cours"
                    : job.failure || "Pas de réponse")}
              </p>
            </article>
          ))}
        </section>
      )}

      <button className="text-button st-full" onClick={onFull}>
        Vue complète (console, réglages, transcription)
      </button>
    </div>
  );
}
