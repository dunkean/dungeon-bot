import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type Session } from "./api";
import { usePlugins } from "./Plugins";

type Combatant = {
  id: string;
  name: string;
  initiative: number;
  tie_break: number;
  hidden: boolean;
};
type Tracker = {
  version: number;
  round: number;
  active_entry_id: string | null;
  waiting_for_md: boolean;
  entries: Combatant[];
};
export function InitiativePanel({
  session,
  personId,
}: {
  session: Session;
  personId: string;
}) {
  const client = useQueryClient();
  const plugins = usePlugins(session.id);
  const [name, setName] = useState("");
  const [character, setCharacter] = useState("");
  const [score, setScore] = useState(10);
  const [bonus, setBonus] = useState(0);
  const [tieBreak, setTieBreak] = useState(0);
  const [roll, setRoll] = useState(false);
  const [hidden, setHidden] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const state = useQuery({
    queryKey: ["initiative", session.id, session.can_manage],
    queryFn: () => api<Tracker>(`/sessions/${session.id}/initiative`),
    refetchInterval: 2000,
  });
  const sheetEnabled =
    plugins.data?.items.some((p) => p.id === "character-sheets" && p.enabled) ??
    false;
  const sheets = useQuery({
    queryKey: ["sheets", session.id, personId, session.can_manage],
    queryFn: () =>
      api<{
        items: {
          id: string;
          name: string;
          sheet: {
            initiative_bonus: number | null;
            initiative_estimated: boolean;
          } | null;
        }[];
      }>(`/sessions/${session.id}/sheets`),
    enabled: sheetEnabled,
  });
  async function run(work: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await work();
      await client.invalidateQueries({ queryKey: ["initiative", session.id] });
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const tracker = state.error ? undefined : state.data;
  const command = (action: string, entry_id?: string) =>
    run(() =>
      api(`/sessions/${session.id}/initiative/commands`, "POST", {
        action,
        entry_id,
        expected_version: tracker?.version,
      }),
    );
  return (
    <section className="panel initiative-panel" aria-label="Initiative">
      <h2>Initiative · Round {tracker?.round ?? 0}</h2>
      {(error || state.error) && (
        <p role="alert" className="alert">
          {error || state.error?.message}
        </p>
      )}
      {session.can_manage && (
        <>
          <details className="initiative-add">
            <summary>Ajouter un combattant</summary>
            <form
              onSubmit={(e) => {
                e.preventDefault();
                void run(async () => {
                  await api(
                    `/sessions/${session.id}/initiative/entries`,
                    "POST",
                    {
                      expected_version: tracker?.version ?? 0,
                      name,
                      character_id: character || null,
                      initiative: roll ? null : score,
                      bonus,
                      tie_break: tieBreak,
                      hidden,
                    },
                  );
                  setName("");
                  setCharacter("");
                });
              }}
            >
              <label htmlFor="initiative-character">
                Personnage de la campagne
              </label>
              <select
                id="initiative-character"
                value={character}
                onChange={(e) => {
                  setCharacter(e.target.value);
                  const char = session.characters.find(
                    (c) => c.id === e.target.value,
                  );
                  if (char) setName(char.name);
                  const sheet = sheets.data?.items.find(
                    (c) => c.id === e.target.value,
                  )?.sheet;
                  if (sheetEnabled && sheet?.initiative_bonus != null)
                    setBonus(sheet.initiative_bonus);
                }}
              >
                <option value="">Combattant libre</option>
                {session.characters.map((c) => (
                  <option value={c.id} key={c.id}>
                    {c.name}
                  </option>
                ))}
              </select>
              <label htmlFor="initiative-name">Nom du combattant</label>
              <input
                id="initiative-name"
                value={name}
                maxLength={100}
                onChange={(e) => setName(e.target.value)}
                required
              />
              <label className="check">
                <input
                  type="checkbox"
                  checked={roll}
                  onChange={(e) => setRoll(e.target.checked)}
                />{" "}
                Lancer un d20 + bonus
              </label>
              {roll ? (
                <>
                  <label htmlFor="initiative-bonus">
                    Bonus à vérifier sur la fiche
                  </label>
                  <input
                    id="initiative-bonus"
                    type="number"
                    min={-100}
                    max={100}
                    value={bonus}
                    onChange={(e) => setBonus(Number(e.target.value))}
                  />
                </>
              ) : (
                <>
                  <label htmlFor="initiative-score">Total d’initiative</label>
                  <input
                    id="initiative-score"
                    type="number"
                    min={-1000}
                    max={1000}
                    value={score}
                    onChange={(e) => setScore(Number(e.target.value))}
                  />
                </>
              )}
              <label htmlFor="initiative-tie">
                Priorité en cas d’égalité (valeur la plus haute en premier)
              </label>
              <input
                id="initiative-tie"
                type="number"
                min={-1000}
                max={1000}
                value={tieBreak}
                onChange={(e) => setTieBreak(Number(e.target.value))}
              />
              <label className="check">
                <input
                  type="checkbox"
                  checked={hidden}
                  onChange={(e) => setHidden(e.target.checked)}
                />{" "}
                Masqué aux joueurs
              </label>
              <button disabled={busy || !name.trim() || !tracker}>
                Ajouter à l’initiative
              </button>
            </form>
          </details>
          <div>
            <button
              disabled={busy || !tracker?.entries.length}
              onClick={() => void command("start")}
            >
              Démarrer / reprendre au début
            </button>
            <button
              disabled={busy || !tracker?.active_entry_id}
              onClick={() => void command("previous")}
            >
              Tour précédent
            </button>
            <button
              disabled={busy || !tracker?.active_entry_id}
              onClick={() => void command("next")}
            >
              Tour suivant
            </button>
            <button
              className="subtle"
              disabled={busy || !tracker?.round}
              onClick={() => void command("stop")}
            >
              Arrêter le combat
            </button>
            <button
              className="subtle"
              disabled={busy || !tracker?.entries.length}
              onClick={() => void command("clear")}
            >
              Vider l’initiative
            </button>
          </div>
        </>
      )}
      {tracker?.waiting_for_md && <p role="status">Au tour du MD.</p>}
      {!tracker?.entries.length && (
        <p className="muted">Aucun combattant visible.</p>
      )}
      <ol>
        {tracker?.entries.map((row) => (
          <li
            key={row.id}
            className={row.id === tracker.active_entry_id ? "active-turn" : ""}
          >
            <strong>
              {row.id === tracker.active_entry_id ? "▶ " : ""}
              {row.name}
            </strong>{" "}
            <span
              className="initiative-score"
              aria-label={`Initiative ${row.initiative}`}
            >
              {row.initiative}
            </span>
            {row.hidden && <span className="badge">Masqué aux joueurs</span>}
            {session.can_manage && (
              <>
                {row.hidden && (
                  <button
                    className="subtle"
                    disabled={busy}
                    onClick={() => void command("reveal", row.id)}
                  >
                    Révéler
                  </button>
                )}
                <button
                  className="subtle"
                  disabled={busy}
                  onClick={() => void command("remove", row.id)}
                >
                  Retirer
                </button>
              </>
            )}
          </li>
        ))}
      </ol>
    </section>
  );
}
