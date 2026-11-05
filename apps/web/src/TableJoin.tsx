// Phone side of a table link (/t#token): take back a persona already in the lobby (its voiceprint is
// kept) or create a new one (name, character, initiative bonus, GM or not), consent, then record the
// voiceprint of a new persona. "Add a player" on the same phone loops back here.
import { useEffect, useRef, useState } from "react";
import { api, type Person } from "./api";
import { getCaptureConstraints } from "./tableTypes";
import type { Seat } from "./TableSeats";
import { AndroidInstall } from "./AndroidInstall";
import {
  claimMovesIdentity,
  parseBonus,
  parseOptionalSaves,
  SAVE_KEYS,
  SAVE_LABELS,
  SAVE_MAX,
  SAVE_MIN,
  INITIATIVE_BONUS_LIMIT,
  type SaveKey,
  type Saves,
} from "./lobbyChatLogic";

// A persona held in the lobby; `voice_ready` is set once its voiceprint exists.
type Persona = Seat & { voice_ready?: boolean };
type Picked = Persona & { initiative_bonus?: number; saves?: Saves | null };
type Peek = {
  session_id: string;
  title: string;
  status: string;
  seats: Persona[];
  consents: Record<string, string>;
  phone: Seat[];
  me: Person | null;
  manager: boolean;
  open: boolean;
  signed_in_account: boolean;
};
type Claim = {
  session_id: string;
  seat: Persona;
  person: Person;
  companion: boolean;
  resume: string | null;
};
const consentLabels: Record<string, string> = {
  capture: "Enregistrement et transcription de ma voix pendant la partie",
  voiceprint: "Empreinte vocale pour reconnaître qui parle",
  session_audio: "Conservation de l’audio de la partie",
  remote_llm: "Envoi du texte de mes répliques à l’IA en ligne annoncée",
};
export const tableLinkKey = (sessionId: string) =>
  `dungeonbot.table-link:${sessionId}`;
const NEW_SEAT = "__new__";
const resumeKey = (seatId: string) => `dungeonbot.seat-resume:${seatId}`;

type Choice = "resume" | "new";
type Draft = {
  player: string;
  character: string;
  bonus: string;
  saves: Record<SaveKey, string>;
  gm: boolean;
};
const emptyDraft = (): Draft => ({
  player: "",
  character: "",
  bonus: "",
  saves: Object.fromEntries(SAVE_KEYS.map((key) => [key, ""])) as Record<
    SaveKey,
    string
  >,
  gm: false,
});

export function TableJoin({
  navigate,
  linkToken,
  addToPhone = false,
}: {
  navigate: (path: string) => void;
  /** Table link token when opened over the lobby rather than from a /t#token URL. */
  linkToken?: string;
  /** Adds a person to this phone: the phone keeps its identity and its running microphone. */
  addToPhone?: boolean;
}) {
  const [token] = useState(() => linkToken ?? location.hash.slice(1));
  const [peek, setPeek] = useState<Peek | null>(null);
  const [error, setError] = useState("");
  const [choice, setChoice] = useState<Choice | null>(null);
  const [picked, setPicked] = useState<Picked | null>(null);
  const [draft, setDraft] = useState<Draft>(emptyDraft);
  const [claimed, setClaimed] = useState<Claim | null>(null);
  const [busy, setBusy] = useState(false);

  async function load() {
    try {
      const data = await api<Peek>("/seat-invite/peek", "POST", { token });
      setPeek(data);
      localStorage.setItem(tableLinkKey(data.session_id), token);
    } catch (failure) {
      setError((failure as Error).message);
    }
  }
  useEffect(() => {
    if (token) void load();
  }, [token]);

  async function claim(seat: Picked, consents: string[]) {
    setBusy(true);
    setError("");
    try {
      const typed = seat.id === NEW_SEAT;
      const result = await api<Claim>("/seat-invite/claim", "POST", {
        token,
        consents,
        ...(addToPhone ? { add_to_phone: true } : {}),
        ...(typed
          ? {
              player: seat.player,
              character: seat.character || null,
              initiative_bonus: seat.initiative_bonus ?? 0,
              ...(seat.saves ? { saves: seat.saves } : {}),
              role: seat.role,
            }
          : {
              seat_id: seat.id,
              resume: localStorage.getItem(resumeKey(seat.id)),
            }),
      });
      if (result.resume)
        localStorage.setItem(resumeKey(result.seat.id), result.resume);
      // Only a real change of identity: this reset remounts the lobby, which stops a running microphone.
      if (claimMovesIdentity(result, peek?.me))
        window.dispatchEvent(new Event("dungeonbot-auth-changed"));
      setPicked(null);
      // Taking back a persona that already has its voiceprint: nothing to record, go straight in.
      const voiceKnown =
        !typed &&
        (seat.voice_ready ||
          result.seat.voice_ready ||
          result.seat.voice_enrolled);
      if (voiceKnown) navigate(`/sessions/${result.session_id}`);
      else setClaimed(result);
    } catch (failure) {
      setError((failure as Error).message);
    } finally {
      setBusy(false);
    }
  }

  if (!token)
    return (
      <section className="panel narrow">
        <p role="alert">
          Lien incomplet : scannez à nouveau le QR code de la table.
        </p>
      </section>
    );
  if (!peek)
    return (
      <section className="panel narrow">
        {error ? <p role="alert">{error}</p> : <p>Ouverture de la table…</p>}
      </section>
    );

  if (claimed)
    return (
      <VoiceOnboarding
        sessionId={peek.session_id}
        claim={claimed}
        onAddPlayer={() => {
          setClaimed(null);
          setChoice(null);
          setDraft(emptyDraft()); // the next player must not inherit this sheet
          void load();
        }}
        onEnter={() => navigate(`/sessions/${peek.session_id}`)}
      />
    );

  const personas = peek.seats;
  const mine = peek.phone;
  const canCreate = peek.open;
  const current: Choice =
    choice ?? (personas.length || !canCreate ? "resume" : "new");
  const link = `${location.origin}/t#${token}`;
  const bonus = parseBonus(draft.bonus);
  const saves = parseOptionalSaves(draft.saves);
  const complete =
    !!draft.player.trim() && bonus !== null && saves !== undefined;
  return (
    <section className="panel narrow table-join">
      <p className="eyebrow">{peek.title}</p>
      <h1>Rejoindre la table</h1>
      {mine.length > 0 && (
        <p className="muted">
          Déjà sur ce téléphone :{" "}
          {mine
            .map(
              (seat) =>
                seat.player + (seat.character ? ` (${seat.character})` : ""),
            )
            .join(", ")}
        </p>
      )}
      {error && <p className="alert">{error}</p>}
      {!picked ? (
        <>
          {canCreate && personas.length > 0 && (
            <div className="join-tabs" role="tablist">
              {(["resume", "new"] as const).map((id) => (
                <button
                  key={id}
                  type="button"
                  role="tab"
                  aria-selected={current === id}
                  className={current === id ? "" : "subtle"}
                  onClick={() => setChoice(id)}
                >
                  {id === "resume" ? "Reprendre" : "Nouveau"}
                </button>
              ))}
            </div>
          )}
          {current === "resume" ? (
            <>
              {personas.length > 0 ? (
                <p className="muted">
                  Qui êtes-vous ? Vous gardez votre voix déjà enregistrée.
                </p>
              ) : (
                <p>
                  Personne n’est encore à cette table. Demandez à l’organisateur
                  de vérifier la liste.
                </p>
              )}
              <div className="seat-choices">
                {personas.map((seat) => (
                  <button
                    key={seat.id}
                    className="seat-choice"
                    onClick={() => setPicked(seat)}
                  >
                    <strong>
                      {seat.player}
                      {seat.role === "gm" ? " · MJ" : ""}
                    </strong>
                    <span>
                      {seat.character ||
                        (seat.role === "gm" ? "Maître de jeu" : "Joueur")}
                      {" · "}
                      {seat.voice_ready || seat.voice_enrolled
                        ? "✓ voix enregistrée"
                        : "voix à faire"}
                    </span>
                  </button>
                ))}
              </div>
            </>
          ) : (
            <form
              className="new-player"
              onSubmit={(e) => {
                e.preventDefault();
                if (!complete) return;
                setPicked({
                  id: NEW_SEAT,
                  player: draft.player.trim(),
                  character: draft.character.trim() || null,
                  role: draft.gm ? "gm" : "player",
                  participant_id: null,
                  person_id: null,
                  claimed: false,
                  claimed_at: null,
                  initiative_bonus: bonus,
                  saves,
                });
              }}
            >
              <label>
                Ton prénom (joueur)
                <input
                  value={draft.player}
                  maxLength={100}
                  autoComplete="given-name"
                  autoFocus
                  required
                  onChange={(e) =>
                    setDraft({ ...draft, player: e.target.value })
                  }
                />
              </label>
              <label>
                Ton personnage
                <input
                  value={draft.character}
                  maxLength={100}
                  placeholder="ex. Thorin"
                  onChange={(e) =>
                    setDraft({ ...draft, character: e.target.value })
                  }
                />
              </label>
              <label>
                Bonus d’initiative
                {/* No numeric inputMode: an iPhone's keypad would have no minus sign. */}
                <input
                  type="number"
                  step={1}
                  min={-INITIATIVE_BONUS_LIMIT}
                  max={INITIATIVE_BONUS_LIMIT}
                  required
                  value={draft.bonus}
                  onChange={(e) =>
                    setDraft({ ...draft, bonus: e.target.value })
                  }
                />
              </label>
              {draft.bonus.trim() !== "" && bonus === null && (
                <p className="alert">
                  Un nombre entier, de −{INITIATIVE_BONUS_LIMIT} à{" "}
                  {INITIATIVE_BONUS_LIMIT}.
                </p>
              )}
              <fieldset className="join-saves">
                <legend>Jets de sauvegarde (facultatif)</legend>
                {SAVE_KEYS.map((key) => (
                  <label key={key}>
                    {SAVE_LABELS[key]}
                    <input
                      type="number"
                      step={1}
                      min={SAVE_MIN}
                      max={SAVE_MAX}
                      value={draft.saves[key]}
                      onChange={(e) =>
                        setDraft({
                          ...draft,
                          saves: { ...draft.saves, [key]: e.target.value },
                        })
                      }
                    />
                  </label>
                ))}
              </fieldset>
              {saves === undefined && (
                <p className="alert">
                  Jets de sauvegarde : nombres entiers, de {SAVE_MIN} à{" "}
                  {SAVE_MAX}.
                </p>
              )}
              <label className="check">
                <input
                  type="checkbox"
                  checked={draft.gm}
                  onChange={(e) => setDraft({ ...draft, gm: e.target.checked })}
                />
                <span>Je suis le MJ</span>
              </label>
              <button disabled={!complete}>Continuer</button>
            </form>
          )}
          {mine.length > 0 && (
            <button
              className="subtle"
              onClick={() => navigate(`/sessions/${peek.session_id}`)}
            >
              Retour au lobby
            </button>
          )}
          {!addToPhone && <AndroidInstall link={link} />}
        </>
      ) : (
        <ConsentStep
          seat={picked}
          scopes={peek.consents}
          busy={busy}
          onBack={() => setPicked(null)}
          onAccept={(scopes) => claim(picked, scopes)}
        />
      )}
    </section>
  );
}

function ConsentStep({
  seat,
  scopes,
  busy,
  onBack,
  onAccept,
}: {
  seat: Picked;
  scopes: Record<string, string>;
  busy: boolean;
  onBack: () => void;
  onAccept: (scopes: string[]) => void;
}) {
  const [checked, setChecked] = useState<Record<string, boolean>>({});
  const all = Object.keys(scopes).every((scope) => checked[scope]);
  return (
    <div className="consent-step">
      <h2>
        {seat.player}
        {seat.character
          ? ` · ${seat.character}`
          : seat.role === "gm"
            ? " · Maître de jeu"
            : ""}
      </h2>
      <p className="muted">
        Pour jouer à cette table, {seat.player} doit accepter (chacun pour soi,
        même sur un téléphone partagé) :
      </p>
      {Object.entries(scopes).map(([scope, text]) => (
        <label className="check" key={scope}>
          <input
            type="checkbox"
            checked={!!checked[scope]}
            onChange={(e) =>
              setChecked({ ...checked, [scope]: e.target.checked })
            }
          />
          <span>
            <strong>{consentLabels[scope] || scope}</strong>
            <br />
            <span className="muted">{text}</span>
          </span>
        </label>
      ))}
      <div className="lobby-invite-actions">
        <button
          disabled={!all || busy}
          onClick={() => onAccept(Object.keys(scopes))}
        >
          C’est moi, continuer
        </button>
        <button className="subtle" onClick={onBack}>
          Retour
        </button>
      </div>
    </div>
  );
}

const TAKE_SECONDS = 10;
const TAKES = 3;

function VoiceOnboarding({
  sessionId,
  claim,
  onAddPlayer,
  onEnter,
}: {
  sessionId: string;
  claim: Claim;
  onAddPlayer: () => void;
  onEnter: () => void;
}) {
  const query =
    `?session_id=${encodeURIComponent(sessionId)}` +
    (claim.companion
      ? `&as_person=${encodeURIComponent(claim.person.id)}`
      : "");
  const [done, setDone] = useState(false);
  const [attempt, setAttempt] = useState<string | null>(null);
  const [takes, setTakes] = useState(0);
  const [seconds, setSeconds] = useState(0);
  const [recording, setRecording] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const [failures, setFailures] = useState(0);
  const stopRef = useRef<((discard?: boolean) => void) | null>(null);
  // Last take kept until the server confirms it (mobile uploads can fail or be slow).
  const pending = useRef<{ attempt: string; pcm: ArrayBuffer } | null>(null);
  const [uploading, setUploading] = useState(false);

  async function upload() {
    const item = pending.current;
    if (!item) return;
    setUploading(true);
    setError("");
    for (let tries = 0; tries < 3; tries++) {
      try {
        const result = await api<{ takes: number }>(
          `/voice-profiles/enroll/${item.attempt}/takes${query}`,
          "POST",
          item.pcm,
        );
        pending.current = null;
        setTakes(result.takes);
        setUploading(false);
        return;
      } catch (failure) {
        if (tries === 2) {
          setError(
            "Envoi de la prise impossible (" +
              (failure as Error).message +
              "). Vérifiez le réseau puis touchez « Renvoyer la prise ».",
          );
        } else await new Promise((resolve) => setTimeout(resolve, 1500));
      }
    }
    setUploading(false);
  }

  useEffect(() => () => stopRef.current?.(true), []);
  useEffect(() => {
    // Seat reclaimed after a reload: skip if this person already has a voiceprint.
    api<{ players: Seat[] }>(`/sessions/${sessionId}/phone`)
      .then((data) => {
        const seat = data.players.find(
          (item) => item.person_id === claim.person.id,
        );
        if (seat?.voice_enrolled) setDone(true);
      })
      .catch(() => {});
  }, [sessionId, claim.person.id]);

  async function start() {
    setError("");
    const result = await api<{ attempt_id: string }>(
      `/voice-profiles/enroll/start${query}`,
      "POST",
      { keep_reference_audio: false },
    );
    setAttempt(result.attempt_id);
    setTakes(0);
    return result.attempt_id;
  }

  async function take() {
    setError("");
    let current = attempt;
    try {
      if (!current) current = await start();
    } catch (failure) {
      setError((failure as Error).message);
      return;
    }
    const media = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, ...getCaptureConstraints() },
      video: false,
    });
    const ctx = new AudioContext();
    await ctx.audioWorklet.addModule("/audio/pcm-worklet.js");
    const source = ctx.createMediaStreamSource(media);
    const node = new AudioWorkletNode(ctx, "dungeonbot-pcm");
    const gain = ctx.createGain();
    gain.gain.value = 0;
    source.connect(node);
    node.connect(gain);
    gain.connect(ctx.destination);
    await ctx.resume();
    setRecording(true);
    setSeconds(0);
    const chunks: ArrayBuffer[] = [];
    let count = 0;
    let stopped = false;
    const finish = (discard = false) => {
      if (stopped) return;
      stopped = true;
      media.getTracks().forEach((track) => track.stop());
      node.disconnect();
      void ctx.close();
      setRecording(false);
      if (discard) return;
      const pcm = new Uint8Array(count * 2);
      let offset = 0;
      for (const chunk of chunks) {
        pcm.set(new Uint8Array(chunk), offset);
        offset += chunk.byteLength;
      }
      pending.current = { attempt: current as string, pcm: pcm.buffer };
      void upload();
    };
    stopRef.current = finish;
    node.port.onmessage = ({ data }) => {
      if (stopped) return;
      chunks.push(data.pcm);
      count += data.pcm.byteLength / 2;
      setSeconds(count / 16000);
      if (count >= TAKE_SECONDS * 16000) finish();
    };
  }

  async function complete() {
    setError("");
    setStatus("Vérification de la voix sur le PC de calcul…");
    try {
      await api(`/voice-profiles/enroll/complete${query}`, "POST", {
        attempt_id: attempt,
      });
      setDone(true);
      setStatus("");
    } catch (failure) {
      setStatus("");
      setFailures((n) => n + 1);
      setError((failure as Error).message + " — recommencez les prises.");
      setAttempt(null);
      setTakes(0);
    }
  }

  const who =
    claim.person.display_name +
    (claim.seat.character ? ` (${claim.seat.character})` : "");
  return (
    <section className="panel narrow table-join">
      <p className="eyebrow">EMPREINTE VOCALE</p>
      <h1>{who}</h1>
      {done ? (
        <>
          <p role="status">
            ✓ Voix enregistrée. {claim.person.display_name} est prêt.
          </p>
          <p className="muted">
            Un autre joueur utilise ce téléphone ? Ajoutez-le maintenant, il
            fera aussi son empreinte.
          </p>
          <div className="lobby-invite-actions">
            <button onClick={onAddPlayer}>
              + Ajouter un joueur sur ce téléphone
            </button>
            <button className="subtle" onClick={onEnter}>
              Entrer dans le lobby
            </button>
          </div>
        </>
      ) : (
        <>
          <p>
            {claim.companion
              ? `Passez le téléphone à ${claim.person.display_name}. `
              : ""}
            Lisez à voix haute, téléphone à 30-50 cm, sans que les autres
            parlent ({TAKES} prises de {TAKE_SECONDS} s) :
          </p>
          <blockquote>
            « La vieille porte s’ouvre sur un escalier de pierre. Je demande à
            mes compagnons s’ils ont aperçu la lumière au fond du couloir. »
            Puis présentez librement votre personnage.
          </blockquote>
          <p role="status">
            Prise {Math.min(takes + (recording || uploading ? 1 : 0), TAKES)}/
            {TAKES}
            {recording ? ` · ${seconds.toFixed(1)} s` : ""}
            {uploading ? " · envoi…" : ""}
          </p>
          <progress max={TAKE_SECONDS} value={recording ? seconds : 0} />
          <div className="lobby-invite-actions">
            {recording ? (
              <button onClick={() => stopRef.current?.()}>
                Terminer la prise
              </button>
            ) : uploading ? (
              <button disabled>Envoi de la prise…</button>
            ) : pending.current ? (
              <button onClick={() => void upload()}>Renvoyer la prise</button>
            ) : takes < TAKES ? (
              <button disabled={!!status} onClick={() => void take()}>
                {takes ? "Prise suivante" : "Commencer l’enregistrement"}
              </button>
            ) : (
              <button disabled={!!status} onClick={() => void complete()}>
                Valider ma voix
              </button>
            )}
          </div>
          {status && <p role="status">{status}</p>}
          {error && <p className="alert">{error}</p>}
          {failures > 0 && (
            <details className="muted">
              <summary>Ça ne passe pas ?</summary>
              <button className="subtle" onClick={onEnter}>
                Entrer quand même sans empreinte (reconnaissance moins bonne)
              </button>
            </details>
          )}
        </>
      )}
    </section>
  );
}
