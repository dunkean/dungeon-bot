import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type Session } from "./api";
import { usePlugins } from "./Plugins";

type Sheet = {
  name: string;
  format: string;
  race: string;
  background: string;
  classes: { name: string; level: number }[];
  abilities_base: Record<string, number>;
  hp_max: number | null;
  initiative_bonus: number | null;
  initiative_estimated: boolean;
  warnings: string[];
  fields: unknown;
};
type Character = {
  id: string;
  name: string;
  owner_person_id: string | null;
  sheet: Sheet | null;
};
export function SheetsPanel({
  session,
  personId,
}: {
  session: Session;
  personId: string;
}) {
  const client = useQueryClient();
  const plugins = usePlugins(session.id);
  const [target, setTarget] = useState("");
  const [owner, setOwner] = useState(personId);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const query = useQuery({
    queryKey: ["sheets", session.id, personId, session.can_manage],
    queryFn: () =>
      api<{ items: Character[] }>(`/sessions/${session.id}/sheets`),
    refetchInterval: 5000,
  });
  const importing = plugins.data?.items.some(
    (p) => p.id === "import.fightclub" && p.enabled,
  );
  async function run(work: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await work();
      await Promise.all([
        client.invalidateQueries({ queryKey: ["sheets", session.id] }),
        client.invalidateQueries({ queryKey: ["session", session.id] }),
      ]);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <section className="panel sheets-panel" aria-label="Fiches de personnage">
      <h2>Fiches de personnage</h2>
      <p className="muted">
        Fiches visibles uniquement à leur propriétaire et aux MD.
      </p>
      {importing && (
        <details>
          <summary>Importer une fiche Fight Club 5e</summary>
          <label htmlFor="sheet-target">Destination</label>
          <select
            id="sheet-target"
            value={target}
            onChange={(e) => setTarget(e.target.value)}
          >
            <option value="">Créer un personnage</option>
            {query.data?.items.map((c) => (
              <option value={c.id} key={c.id}>
                Remplacer la fiche : {c.name}
              </option>
            ))}
          </select>
          {session.can_manage && !target && (
            <>
              <label htmlFor="sheet-owner">Propriétaire</label>
              <select
                id="sheet-owner"
                value={owner}
                onChange={(e) => setOwner(e.target.value)}
              >
                <option value={personId}>Moi</option>
                {session.participants
                  .filter((p) => p.person.id !== personId)
                  .map((p) => (
                    <option value={p.person.id} key={p.person.id}>
                      {p.person.display_name}
                    </option>
                  ))}
              </select>
            </>
          )}
          <label htmlFor="fightclub-file">
            Fichier XML exporté depuis Fight Club 5e
          </label>
          <input
            id="fightclub-file"
            type="file"
            accept=".xml"
            disabled={busy}
            onChange={(e) => {
              const file = e.target.files?.[0];
              e.target.value = "";
              if (file)
                void run(async () => {
                  if (file.size > 1_000_000)
                    throw new Error("La fiche dépasse 1 Mo.");
                  const params = new URLSearchParams(
                    target
                      ? { character_id: target }
                      : { owner_person_id: owner },
                  );
                  await api(
                    `/sessions/${session.id}/imports/fightclub?${params}`,
                    "POST",
                    await file.arrayBuffer(),
                  );
                });
            }}
          />
          <p className="muted">
            Un personnage par fichier. Remplacer une fiche conserve le
            personnage existant. Vérifiez les valeurs proposées avant de jouer.
          </p>
        </details>
      )}
      {(error || query.error) && (
        <p className="alert" role="alert">
          {error || query.error?.message}
        </p>
      )}
      {!query.error &&
        query.data?.items.map((c) => (
          <article className="knowledge-card" key={c.id}>
            <h3>{c.name}</h3>
            {c.sheet ? (
              <>
                <p>
                  {c.sheet.race} ·{" "}
                  {c.sheet.classes
                    .map((k) => `${k.name} ${k.level}`)
                    .join(" / ")}
                </p>
                <p>{c.sheet.background}</p>
                <p>
                  PV max : {c.sheet.hp_max ?? "non renseignés"} · Bonus
                  d’initiative : {c.sheet.initiative_bonus ?? "non renseigné"}
                  {c.sheet.initiative_estimated
                    ? " (estimation à vérifier)"
                    : ""}
                </p>
                <dl
                  className="ability-grid"
                  aria-label="Caractéristiques importées"
                >
                  {Object.entries(c.sheet.abilities_base).map(
                    ([key, value]) => (
                      <div key={key}>
                        <dt>
                          {(
                            {
                              str: "Force",
                              dex: "Dextérité",
                              con: "Constitution",
                              int: "Intelligence",
                              wis: "Sagesse",
                              cha: "Charisme",
                            } as Record<string, string>
                          )[key] || key.toUpperCase()}
                        </dt>
                        <dd>{value}</dd>
                      </div>
                    ),
                  )}
                </dl>
                {c.sheet.warnings.map((w, i) => (
                  <p className="muted" key={i}>
                    {w}
                  </p>
                ))}
                <details>
                  <summary>
                    Tous les champs importés : équipement, sorts, traits et
                    notes
                  </summary>
                  <pre className="scenario-text">
                    {JSON.stringify(c.sheet.fields, null, 2)}
                  </pre>
                </details>
                <button
                  className="subtle danger"
                  disabled={busy}
                  onClick={() =>
                    void run(() =>
                      api(`/sessions/${session.id}/sheets/${c.id}`, "DELETE"),
                    )
                  }
                >
                  Supprimer la fiche importée
                </button>
              </>
            ) : (
              <p className="muted">Aucune fiche importée.</p>
            )}
          </article>
        ))}
    </section>
  );
}
