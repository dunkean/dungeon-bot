import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, type Session } from "./api";
import { AudioPlayback } from "./AudioPlayback";

type Action = (fn: () => Promise<unknown>) => Promise<void>;
type Chunk = {
  id: string;
  start_ms: number;
  end_ms: number;
  expires_at: string;
  device_id?: string;
};

export function SessionData({
  session,
  action,
  onDeleted,
}: {
  session: Session;
  action: Action;
  onDeleted: () => void;
}) {
  const [cursor, setCursor] = useState<Chunk | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [confirmation, setConfirmation] = useState("");
  const audio = useQuery({
    queryKey: ["retained-audio", session.id, cursor?.id],
    queryFn: () =>
      api<Chunk[]>(
        `/sessions/${session.id}/retained-audio?limit=50${cursor ? `&after_ms=${cursor.start_ms}&after_id=${cursor.id}` : ""}`,
      ),
    refetchInterval: 10000,
  });
  const editing = ["DRAFT", "READY"].includes(session.status);
  const deleting = !["LIVE", "PAUSED", "STOPPING"].includes(session.status);
  return (
    <section className="panel">
      <h2>Conservation et confidentialité</h2>
      <p>
        Audio de partie :{" "}
        {session.settings.retain_audio
          ? `autorisé avec les consentements individuels, ${session.settings.audio_retention_days} jour(s)`
          : "désactivé"}
        .
      </p>
      <p>
        Transcription :{" "}
        {session.settings.transcript_retention_days
          ? `${session.settings.transcript_retention_days} jour(s) après la fin de partie`
          : "jusqu’à suppression explicite"}
        .
      </p>
      {session.can_manage && editing && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            const form = new FormData(event.currentTarget);
            action(() =>
              api(`/sessions/${session.id}`, "PATCH", {
                title: form.get("title"),
                settings: {
                  retain_audio: form.get("retain") === "on",
                  audio_retention_days: Number(form.get("audioDays")),
                  transcript_retention_days: form.get("transcriptDays")
                    ? Number(form.get("transcriptDays"))
                    : null,
                  remote_llm_opt_in: form.get("remote") === "on",
                },
              }),
            );
          }}
        >
          <label>
            Titre de la partie
            <input
              name="title"
              defaultValue={session.title}
              required
              maxLength={160}
            />
          </label>
          <label className="check">
            <input
              type="checkbox"
              name="retain"
              defaultChecked={session.settings.retain_audio}
            />
            Conserver l’audio de partie
          </label>
          <label>
            Conservation audio (jours)
            <input
              name="audioDays"
              type="number"
              min={1}
              max={30}
              required
              defaultValue={session.settings.audio_retention_days}
            />
          </label>
          <label>
            Conservation de la transcription (jours)
            <input
              name="transcriptDays"
              type="number"
              min={1}
              max={3650}
              defaultValue={session.settings.transcript_retention_days || ""}
            />
          </label>
          <p className="muted">
            Laisser vide pour conserver la transcription jusqu’à sa suppression.
            Les paramètres sont figés dès le démarrage.
          </p>
          <label className="check">
            <input
              type="checkbox"
              name="remote"
              defaultChecked={session.settings.remote_llm_opt_in}
            />
            Autoriser une classification distante, avec les consentements
            individuels requis
          </label>
          <button>Enregistrer les paramètres</button>
        </form>
      )}
      <h3>Extraits audio conservés</h3>
      {audio.error && <p role="alert">{audio.error.message}</p>}
      {!audio.isPending && !audio.error && !audio.data?.length && (
        <p>Aucun extrait audio disponible sur cette page.</p>
      )}
      {audio.data?.map((chunk) => (
        <p key={chunk.id}>
          <button
            className="subtle"
            aria-pressed={selected === chunk.id}
            onClick={() => setSelected(chunk.id)}
          >
            Choisir l’extrait à {(chunk.start_ms / 1000).toFixed(1)} s
          </button>
          <span className="muted">
            {" "}
            ·{" "}
            {session.devices.find((device) => device.id === chunk.device_id)
              ?.name || "Microphone non renseigné"}{" "}
            · expire le {new Date(chunk.expires_at).toLocaleString("fr-FR")}
          </span>
        </p>
      ))}
      {selected && (
        <AudioPlayback
          key={selected}
          path={`/sessions/${session.id}/retained-audio/${selected}`}
          label="Charger cet extrait"
          expiresAt={
            audio.data?.find((chunk) => chunk.id === selected)?.expires_at
          }
        />
      )}
      <div className="chips">
        {cursor && (
          <button
            className="subtle"
            onClick={() => {
              setCursor(null);
              setSelected(null);
            }}
          >
            Revenir au début des extraits
          </button>
        )}
        {audio.data?.length === 50 && (
          <button
            className="subtle"
            onClick={() => {
              setCursor(audio.data![49]);
              setSelected(null);
            }}
          >
            Extraits suivants
          </button>
        )}
      </div>
      {session.can_manage && (
        <>
          <button
            className="danger"
            onClick={() =>
              action(async () => {
                await api(`/sessions/${session.id}/retained-audio`, "DELETE");
                setSelected(null);
                setCursor(null);
              })
            }
          >
            Purger l’audio conservé et désactiver sa conservation
          </button>
          <h3>Supprimer la partie</h3>
          <p>
            La transcription, ses révisions et ses extraits audio seront
            effacés. Télécharger un export auparavant si vous souhaitez le
            conserver.
          </p>
          {deleting ? (
            <>
              <label>
                Confirmer la suppression de la partie
                <input
                  value={confirmation}
                  onChange={(event) => setConfirmation(event.target.value)}
                  placeholder="SUPPRIMER"
                  autoComplete="off"
                />
              </label>
              <button
                className="danger"
                disabled={confirmation !== "SUPPRIMER"}
                onClick={() =>
                  action(async () => {
                    await api(`/sessions/${session.id}`, "DELETE");
                    onDeleted();
                  })
                }
              >
                Supprimer définitivement cette partie
              </button>
            </>
          ) : (
            <p>Arrêtez la capture avant de supprimer la partie.</p>
          )}
        </>
      )}
    </section>
  );
}
