import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type Session } from "./api";

type Source = {
  document_id: string;
  document_title: string;
  revision: string;
  line_start: number;
  line_end: number;
};
type Scene = { id: string; title: string; details?: string; source: Source };
type Item = Scene & {
  kind: "test" | "event" | "encounter";
  scene_title: string;
};
type Document = {
  id: string;
  filename: string;
  kind: string;
  scenes: number;
  characters: number;
};
type Context = {
  scenario: { id: string; title: string } | null;
  version: number;
  confirmed_scene_id: string | null;
  completed: string[];
  current_scene: Scene | null;
  suggested_scene: Scene | null;
  ambiguous: boolean;
  scene_origin: string;
  scenes: Scene[];
  upcoming: Item[];
  passages: { id: string; text: string; source: Source }[];
  transcript_sources: { id: string; revision: number }[];
};

function Citation({ source }: { source: Source }) {
  return (
    <small className="muted">
      {source.document_title} · lignes {source.line_start}–{source.line_end} ·
      réf. {source.revision.slice(0, 8)}
    </small>
  );
}

export function ScenarioPanel({ session }: { session: Session }) {
  const client = useQueryClient();
  const [selection, setSelection] = useState<string | null>(null);
  const [title, setTitle] = useState("");
  const [text, setText] = useState("");
  const [filename, setFilename] = useState("scenario.md");
  const [kind, setKind] = useState("scenario");
  const [question, setQuestion] = useState("");
  const [submitted, setSubmitted] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [preview, setPreview] = useState<{
    filename: string;
    text: string;
  } | null>(null);
  const context = useQuery({
    queryKey: ["scenario", session.id, submitted],
    queryFn: () =>
      api<Context>(
        `/sessions/${session.id}/scenario${submitted ? "/questions" : ""}`,
        submitted ? "POST" : "GET",
        submitted ? { question: submitted } : undefined,
      ),
    refetchInterval: 5000,
  });
  const library = useQuery({
    queryKey: ["scenarios", session.campaign_id],
    queryFn: () =>
      api<{ items: { id: string; title: string }[] }>(
        `/campaigns/${session.campaign_id}/scenarios`,
      ),
  });
  const chosen = selection ?? context.data?.scenario?.id ?? "";
  const docs = useQuery({
    queryKey: ["scenario-docs", chosen],
    queryFn: () => api<{ items: Document[] }>(`/scenarios/${chosen}/documents`),
    enabled: !!chosen,
  });
  async function run(work: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await work();
      await Promise.all([
        client.invalidateQueries({ queryKey: ["scenario", session.id] }),
        client.invalidateQueries({
          queryKey: ["scenarios", session.campaign_id],
        }),
        client.invalidateQueries({ queryKey: ["scenario-docs"] }),
      ]);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const state = context.error ? undefined : context.data;
  async function progress(
    scene: string | null,
    completed = state?.completed ?? [],
  ) {
    await run(() =>
      api(`/sessions/${session.id}/scenario/progress`, "PATCH", {
        expected_version: state?.version,
        current_scene_id: scene,
        completed,
      }),
    );
  }
  return (
    <section className="panel scenario-panel" aria-label="Scénario privé du MD">
      <div className="eyebrow">Vos notes, à l’abri des regards</div>
      <h2>Suivi du scénario</h2>
      <p className="muted">
        Scènes et préparatifs issus de vos documents, actualisés depuis les
        dernières répliques finalisées. Aucun document n’est envoyé au
        fournisseur de calcul.
      </p>
      <details>
        <summary>Scénario et documents</summary>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void run(async () => {
              const created = await api<{ id: string }>(
                `/campaigns/${session.campaign_id}/scenarios`,
                "POST",
                { title },
              );
              await api(`/sessions/${session.id}/scenario`, "PUT", {
                scenario_id: created.id,
              });
              setSelection(created.id);
              setTitle("");
              setPreview(null);
            });
          }}
        >
          <label htmlFor="scenario-title">Nouveau scénario</label>
          <input
            id="scenario-title"
            maxLength={160}
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            placeholder="Le phare des brumes"
            required
          />
          <button disabled={busy || !title.trim()}>Créer et utiliser</button>
        </form>
        <label htmlFor="scenario-selection">Bibliothèque de la campagne</label>
        <select
          id="scenario-selection"
          value={chosen}
          onChange={(e) => {
            setSelection(e.target.value);
            setPreview(null);
          }}
        >
          <option value="">Choisir un scénario</option>
          {library.data?.items.map((s) => (
            <option key={s.id} value={s.id}>
              {s.title}
            </option>
          ))}
        </select>
        <button
          disabled={busy || !chosen}
          onClick={() =>
            void run(() =>
              api(`/sessions/${session.id}/scenario`, "PUT", {
                scenario_id: chosen,
              }),
            )
          }
        >
          Utiliser dans cette partie
        </button>
        {state?.scenario && (
          <button
            className="subtle"
            disabled={busy}
            onClick={() =>
              void run(() =>
                api(`/sessions/${session.id}/scenario`, "PUT", {
                  scenario_id: null,
                }),
              )
            }
          >
            Détacher de la partie
          </button>
        )}
        {!!chosen && (
          <>
            <label htmlFor="document-kind">Type du document</label>
            <select
              id="document-kind"
              value={kind}
              onChange={(e) => setKind(e.target.value)}
            >
              <option value="scenario">Scénario : scènes et préparatifs</option>
              <option value="reference">
                Document annexe : lieux, personnages, notes
              </option>
            </select>
            <label htmlFor="scenario-file">Importer un fichier</label>
            <input
              id="scenario-file"
              type="file"
              accept=".md,.markdown,.txt,.pdf,.docx"
              disabled={busy}
              onChange={(e) => {
                const file = e.target.files?.[0];
                e.target.value = "";
                if (file)
                  void run(async () => {
                    if (file.size > 1_000_000)
                      throw new Error("Le fichier dépasse 1 Mo.");
                    await api(
                      `/scenarios/${chosen}/upload?filename=${encodeURIComponent(file.name)}&kind=${kind}`,
                      "POST",
                      await file.arrayBuffer(),
                    );
                  });
              }}
            />
            <p className="muted">
              Markdown, TXT UTF-8, PDF texte ou DOCX · 1 Mo par fichier. Pour
              structurer : ## Scène, puis ### Test, ### Événement ou ###
              Rencontre. Un PDF scanné doit d’abord passer par un OCR.
            </p>
            <form
              onSubmit={(e) => {
                e.preventDefault();
                void run(async () => {
                  await api(`/scenarios/${chosen}/documents`, "POST", {
                    filename,
                    text,
                    kind,
                  });
                  setText("");
                });
              }}
            >
              <label htmlFor="scenario-filename">
                Nom du document à coller
              </label>
              <input
                id="scenario-filename"
                value={filename}
                maxLength={200}
                required
                onChange={(e) => setFilename(e.target.value)}
              />
              <label htmlFor="scenario-text">
                Texte du scénario ou des notes
              </label>
              <textarea
                id="scenario-text"
                value={text}
                maxLength={300000}
                required
                onChange={(e) => setText(e.target.value)}
                placeholder={
                  "## La tour abandonnée\nLes aventuriers découvrent une porte scellée.\n### Test : ouvrir la porte\nDifficulté et conséquences prévues par votre scénario."
                }
              />
              <button disabled={busy || !text.trim()}>
                Intégrer le document
              </button>
            </form>
            {docs.data?.items.map((d) => (
              <div key={d.id} className="scenario-document">
                <span>
                  {d.filename} · {d.scenes} scène(s) · {d.characters} caractères
                </span>
                <button
                  className="subtle"
                  disabled={busy}
                  onClick={() =>
                    void run(async () =>
                      setPreview(
                        await api(`/scenarios/${chosen}/documents/${d.id}`),
                      ),
                    )
                  }
                >
                  Lire
                </button>
                <button
                  className="subtle danger"
                  disabled={busy}
                  onClick={() =>
                    void run(async () => {
                      await api(
                        `/scenarios/${chosen}/documents/${d.id}`,
                        "DELETE",
                      );
                      setPreview(null);
                    })
                  }
                >
                  Supprimer ce document
                </button>
              </div>
            ))}
            {preview && (
              <details open>
                <summary>{preview.filename} · texte extrait</summary>
                <pre className="scenario-text">{preview.text}</pre>
              </details>
            )}
          </>
        )}
      </details>
      {(error || context.error || library.error || docs.error) && (
        <p className="alert" role="alert">
          {error ||
            context.error?.message ||
            library.error?.message ||
            docs.error?.message}
        </p>
      )}
      {!state?.scenario && (
        <p>Créez ou choisissez un scénario pour activer le suivi.</p>
      )}
      {state?.scenario && (
        <>
          <h3>{state.scenario.title}</h3>
          <label htmlFor="scene-selection">Scène en cours</label>
          <select
            id="scene-selection"
            disabled={busy}
            value={state.confirmed_scene_id || ""}
            onChange={(e) => void progress(e.target.value || null)}
          >
            <option value="">Détection depuis la transcription</option>
            {state.scenes.map((s) => (
              <option key={s.id} value={s.id}>
                {s.title}
              </option>
            ))}
          </select>
          {state.current_scene ? (
            <article className="knowledge-card current-scene">
              <span className="badge">
                {state.scene_origin === "confirmed"
                  ? "Confirmée par le MD"
                  : "Détectée · à confirmer"}
              </span>
              <h3>{state.current_scene.title}</h3>
              <p className="knowledge-answer">{state.current_scene.details}</p>
              <Citation source={state.current_scene.source} />
              {state.scene_origin !== "confirmed" && (
                <button
                  disabled={busy}
                  onClick={() => void progress(state.current_scene!.id)}
                >
                  Confirmer cette scène
                </button>
              )}
            </article>
          ) : (
            <p>
              {state.ambiguous
                ? "Plusieurs scènes correspondent. Sélectionnez la scène en cours."
                : "La transcription ne permet pas encore d’identifier une scène. Vous pouvez la sélectionner."}
            </p>
          )}
          {state.confirmed_scene_id &&
            state.suggested_scene &&
            state.suggested_scene.id !== state.confirmed_scene_id && (
              <p>
                Autre scène repérée : {state.suggested_scene.title}.{" "}
                <button
                  disabled={busy}
                  onClick={() => void progress(state.suggested_scene!.id)}
                >
                  Passer à cette scène
                </button>
              </p>
            )}
          <h3>Tests, événements et rencontres à préparer</h3>
          <p className="muted">
            Éléments non terminés de cette scène et des deux suivantes, dans
            l’ordre du document. Les embranchements restent au choix du MD.
          </p>
          {!state.upcoming.length && (
            <p>Aucun préparatif structuré retrouvé pour la scène en cours.</p>
          )}
          <div className="preparation-grid">
            {state.upcoming.map((item) => (
              <article className="knowledge-card" key={item.id}>
                <span className="badge">
                  {
                    {
                      test: "Test",
                      event: "Événement",
                      encounter: "Rencontre",
                    }[item.kind]
                  }
                </span>
                <h4>{item.title}</h4>
                <p className="muted">{item.scene_title}</p>
                <p className="knowledge-answer">{item.details}</p>
                <Citation source={item.source} />
                <button
                  className="subtle"
                  disabled={busy}
                  onClick={() =>
                    void progress(state.confirmed_scene_id, [
                      ...state.completed,
                      item.id,
                    ])
                  }
                >
                  Marquer terminé
                </button>
              </article>
            ))}
          </div>
          {!!state.completed.length && (
            <button
              className="subtle"
              disabled={busy}
              onClick={() => void progress(state.confirmed_scene_id, [])}
            >
              Réouvrir les préparatifs terminés ({state.completed.length})
            </button>
          )}
          <form
            onSubmit={(e) => {
              e.preventDefault();
              setSubmitted(question.trim());
            }}
          >
            <label htmlFor="scenario-question">
              Question sur votre scénario
            </label>
            <textarea
              id="scenario-question"
              maxLength={2000}
              value={question}
              onChange={(e) => setQuestion(e.target.value)}
              placeholder="Que sait le gardien ? Quels indices dans cette pièce ?"
            />
            <button disabled={!question.trim()}>
              Rechercher dans les documents
            </button>
            {submitted && (
              <button
                type="button"
                className="subtle"
                onClick={() => {
                  setSubmitted("");
                  setQuestion("");
                }}
              >
                Revenir au suivi automatique
              </button>
            )}
          </form>
          <h3>
            Passages utiles{" "}
            {submitted ? `· ${submitted}` : "depuis la transcription"}
          </h3>
          <p className="muted">
            Recherche documentaire locale · extraits cités, sans génération IA ·{" "}
            {state.transcript_sources.length} réplique(s).
          </p>
          {!state.passages.length && (
            <p>Aucun passage pertinent trouvé dans vos documents.</p>
          )}
          {state.passages.map((p) => (
            <blockquote key={p.id}>
              <p className="knowledge-answer">{p.text}</p>
              <Citation source={p.source} />
            </blockquote>
          ))}
        </>
      )}
    </section>
  );
}
