// Lobby "game context" (GM): campaign / characters / places / previous sessions, sent to the
// transcript curation (Haiku) so it recognises names and follows the story. Live during the game.
import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, APIError, type Session } from "./api";
import { tableStatusKey } from "./TableConsole";
import type { TableStatus } from "./tableTypes";

type GameContextValue = { context: string; previous: string };
type ContextReply = GameContextValue & { worker?: string };

const MAX = 4000;
const PLACEHOLDER = `Ex. :
Univers : Les Royaumes Oubliés, campagne « La Mine perdue de Phandelver ».
PJ : Thorin (nain guerrier, joué par Marc), Elowen (elfe magicienne, jouée par Julie).
PNJ / lieux : Gundren Rocherond, Sildar Hallwinter, Phandaline, le Dragon de Verre, Klarg (bugbear).
Mots à reconnaître : Tresendar, Cragmaw, Nezznar…`;

export function GameContextPanel({ session }: { session: Session }) {
  const client = useQueryClient();
  const key = ["game-context", session.id];
  const stored = useQuery<GameContextValue>({
    queryKey: key,
    queryFn: () =>
      api<GameContextValue>(`/sessions/${session.id}/table/context`),
  });
  const [context, setContext] = useState("");
  const [previous, setPrevious] = useState("");
  const [toCampaign, setToCampaign] = useState(true);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  useEffect(() => {
    if (stored.data) {
      setContext(stored.data.context || "");
      setPrevious(stored.data.previous || "");
    }
  }, [stored.data]);
  // Subscribes to the console's 1 Hz status cache without polling on its own.
  const live = useQuery<TableStatus>({
    queryKey: tableStatusKey(session.id),
    queryFn: () => api<TableStatus>(`/sessions/${session.id}/table/status`),
    enabled: false,
  });
  const liveSummary = live.data?.curation?.summary || "";
  const dirty =
    !!stored.data &&
    (context !== (stored.data.context || "") ||
      previous !== (stored.data.previous || ""));

  async function save() {
    setBusy(true);
    setMessage(null);
    try {
      const reply = await api<ContextReply>(
        `/sessions/${session.id}/table/context`,
        "PUT",
        { context, previous, save_to_campaign: toCampaign },
      );
      client.setQueryData(key, {
        context: reply.context,
        previous: reply.previous,
      });
      setMessage(
        reply.worker === "applied"
          ? "Enregistré et appliqué à la partie en cours."
          : reply.worker === "error"
            ? "Enregistré, mais le calcul a refusé la mise à jour (repris au prochain démarrage)."
            : "Enregistré : pris en compte au démarrage de la partie.",
      );
    } catch (error) {
      setMessage(
        error instanceof APIError ? error.message : "Échec de l'enregistrement",
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <details className="panel game-context">
      <summary>
        <strong>Contexte de la partie</strong>
        <span className="muted">
          {" "}
          — aide la correction du texte (noms, lieux, fil de l'histoire)
        </span>
      </summary>
      <p className="muted">
        Envoyé au correcteur (Haiku) avec chaque lot de répliques. Modifiable
        pendant la partie. Les noms propres listés ici sont mieux reconnus ; le
        lexique de la campagne reste utilisé aussi.
      </p>
      <label>
        Univers, personnages, PNJ, lieux, vocabulaire
        <textarea
          rows={7}
          maxLength={MAX}
          value={context}
          placeholder={PLACEHOLDER}
          onChange={(e) => setContext(e.target.value)}
        />
        <span className="muted">
          {context.length} / {MAX}
        </span>
      </label>
      <label>
        Résumé des séances précédentes
        <textarea
          rows={6}
          maxLength={MAX}
          value={previous}
          placeholder="Où en est l'histoire : dernière scène, PNJ rencontrés, objectifs en cours…"
          onChange={(e) => setPrevious(e.target.value)}
        />
        <span className="muted">
          {previous.length} / {MAX}
        </span>
      </label>
      {liveSummary && (
        <div className="game-context-live">
          <p className="muted">
            Résumé automatique de la séance en cours (mis à jour par Haiku) :
          </p>
          <blockquote>{liveSummary}</blockquote>
          <button
            type="button"
            className="secondary"
            onClick={() =>
              setPrevious(
                (old) => (old.trim() ? old.trim() + "\n\n" : "") + liveSummary,
              )
            }
          >
            Ajouter au résumé des séances précédentes
          </button>
        </div>
      )}
      <label className="check">
        <input
          type="checkbox"
          checked={toCampaign}
          onChange={(e) => setToCampaign(e.target.checked)}
        />
        Reprendre ce contexte dans les prochaines parties de la campagne
      </label>
      <p>
        <button type="button" disabled={busy || !dirty} onClick={save}>
          {busy ? "Enregistrement…" : "Enregistrer le contexte"}
        </button>
        {message && <span className="muted"> {message}</span>}
        {stored.error && (
          <span className="alert"> Impossible de charger le contexte.</span>
        )}
      </p>
    </details>
  );
}
