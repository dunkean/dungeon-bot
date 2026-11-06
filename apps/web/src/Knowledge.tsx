import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type Session } from "./api";

type Base = {
  id: string;
  name: string;
  edition: string;
  revision: string;
  languages: string[];
  records: number;
  attribution: string;
  repository: string;
  content_license: string;
  is_default: boolean;
  coverage?: {
    official_french_pdf_included?: boolean;
    completeness?: string;
    structured_languages?: string[];
    french_rules?: string[];
  };
  official_sources?: { reference?: string; french_pdf?: string };
};
type Citation = {
  id: string;
  title: string;
  excerpt: string;
  language: string;
  source_url: string;
  base_id: string;
  revision: string;
};
type Job = {
  id: string;
  question: string;
  agent: string;
  utterance_id: string | null;
  asker?: string | null;
  status: string;
  source_revision: number | null;
  result: {
    answer: string;
    method: string;
    model: string | null;
    citations: Citation[];
  } | null;
  failure: string | null;
};

export function KnowledgeSelect({
  selected,
  disabled = false,
}: {
  selected?: string | null;
  disabled?: boolean;
}) {
  const [choice, setChoice] = useState<string | undefined>();
  const plugins = useQuery({
    queryKey: ["installed-plugins"],
    queryFn: () => api<{ items: { id: string }[] }>("/plugins"),
  });
  const bases = useQuery({
    queryKey: ["knowledge-bases"],
    queryFn: () => api<Base[]>("/knowledge/bases"),
    staleTime: Infinity,
    enabled: plugins.data?.items.some((p) => p.id === "knowledge") ?? false,
  });
  if (plugins.data && !plugins.data.items.some((p) => p.id === "knowledge"))
    return null;
  return (
    <label>
      Base de jeu
      <select
        aria-label="Base de jeu"
        name="knowledgeBase"
        value={
          choice ??
          selected ??
          bases.data?.find((base) => base.is_default)?.id ??
          bases.data?.[0]?.id ??
          ""
        }
        onChange={(event) => setChoice(event.target.value)}
        disabled={disabled || !bases.data?.length}
        required
      >
        {bases.data?.map((base) => (
          <option value={base.id} key={base.id}>
            {base.name} ·{" "}
            {base.coverage?.french_rules?.length
              ? "EN · extraits FR"
              : base.languages.join(" / ")}
            {base.is_default ? " · recommandé" : ""}
          </option>
        ))}
      </select>
      {bases.error && (
        <span role="alert">Impossible de charger les bases de jeu.</span>
      )}
    </label>
  );
}

export function KnowledgeSettings({
  session,
  refresh,
}: {
  session: Session;
  refresh: () => Promise<unknown>;
}) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const editable = ["DRAFT", "READY"].includes(session.status);
  const bases = useQuery({
    queryKey: ["knowledge-bases"],
    queryFn: () => api<Base[]>("/knowledge/bases"),
    staleTime: Infinity,
  });
  const base = bases.data?.find(
    (base) => base.id === session.knowledge_base_id,
  );
  return (
    <section className="panel">
      <h2>Système de jeu et références</h2>
      <p>
        {base?.name || "Aucune base sélectionnée pour cette ancienne partie"}
      </p>
      {base && (
        <p className="muted">
          {base.edition} · {base.records.toLocaleString("fr-FR")} entrées ·
          version figée pour la partie
        </p>
      )}
      {base &&
        !(base.coverage?.structured_languages || base.languages).includes(
          "fr",
        ) && (
          <p className="muted">
            Les sources structurées de cette base sont en anglais. L’assistant
            peut répondre en français ; les extraits cités restent dans leur
            langue d’origine.
          </p>
        )}
      {!!base?.coverage?.french_rules?.length && (
        <p className="muted">
          Des extraits français officiels sont aussi indexés pour la
          concentration et l’épuisement. Ils ne couvrent pas tout le SRD
          français.
        </p>
      )}
      {base?.official_sources?.french_pdf && (
        <p>
          <a
            href={base.official_sources.french_pdf}
            target="_blank"
            rel="noopener noreferrer"
          >
            Consulter le SRD officiel en français (PDF) ↗
          </a>
          {base.coverage?.official_french_pdf_included === false && (
            <span className="muted"> · PDF non indexé dans cette base</span>
          )}
        </p>
      )}
      {session.can_manage && editable && (
        <form
          key={session.knowledge_base_id}
          onSubmit={async (event) => {
            event.preventDefault();
            const form = new FormData(event.currentTarget);
            setBusy(true);
            setError("");
            try {
              await api(`/sessions/${session.id}`, "PATCH", {
                knowledge_base_id: form.get("knowledgeBase"),
              });
              await refresh();
            } catch (error) {
              setError((error as Error).message);
            } finally {
              setBusy(false);
            }
          }}
        >
          <KnowledgeSelect selected={session.knowledge_base_id} />
          <button disabled={busy}>Choisir cette base</button>
        </form>
      )}
      <p className="muted">
        Les questions de règles et de lore détectées dans les répliques
        finalisées sont traitées à côté du direct. Les agents citent la base
        choisie. Le SRD ne contient pas tous les univers ni tous les
        suppléments.
      </p>
      {!editable && <p>Base figée depuis le démarrage de la partie.</p>}
      {error && (
        <p role="alert" className="alert">
          {error}
        </p>
      )}
    </section>
  );
}

export function KnowledgePanel({ session }: { session: Session }) {
  const client = useQueryClient();
  const [question, setQuestion] = useState("");
  const [deep, setDeep] = useState(false);
  const [auto, setAuto] = useState(!!session.settings.auto_rules_questions);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const query = useQuery({
    queryKey: ["knowledge", session.id],
    queryFn: () =>
      api<{ base: Base | null; items: Job[] }>(
        `/sessions/${session.id}/knowledge`,
      ),
    refetchInterval: 2500,
  });
  const enabled = !!session.knowledge_base_id;
  return (
    <aside
      className="panel knowledge-panel"
      aria-label="Références de la partie"
    >
      <div className="eyebrow">La bibliothèque de la table</div>
      <h2>Règles et lore</h2>
      <p className="muted">
        {query.data?.base?.name || "Choisissez une base dans le lobby"}
      </p>
      {session.can_manage && (
        <label className="deep-toggle">
          <input
            type="checkbox"
            checked={auto}
            onChange={async (event) => {
              const value = event.target.checked;
              setAuto(value);
              try {
                await api(`/sessions/${session.id}/knowledge/auto`, "PUT", {
                  enabled: value,
                });
                await client.invalidateQueries({
                  queryKey: ["session", session.id],
                });
              } catch (failure) {
                setAuto(!value);
                setError((failure as Error).message);
              }
            }}
          />{" "}
          Réponses automatiques : l’agent repère les questions de règles dites à
          la table et y répond directement (Haiku)
        </label>
      )}
      <details className="manual-question">
        <summary>Poser une question aux références</summary>
        <form
          onSubmit={async (event) => {
            event.preventDefault();
            setBusy(true);
            setError("");
            try {
              await api(`/sessions/${session.id}/knowledge/questions`, "POST", {
                question,
                model: deep ? "smart" : "fast",
              });
              setQuestion("");
              await client.invalidateQueries({
                queryKey: ["knowledge", session.id],
              });
            } catch (error) {
              setError((error as Error).message);
            } finally {
              setBusy(false);
            }
          }}
        >
          <label htmlFor="knowledge-question">Question à la base</label>
          <textarea
            id="knowledge-question"
            value={question}
            onChange={(event) => setQuestion(event.target.value)}
            maxLength={2000}
            placeholder="Comment fonctionne la concentration ?"
            disabled={!enabled}
          />
          <label className="deep-toggle">
            <input
              type="checkbox"
              checked={deep}
              onChange={(event) => setDeep(event.target.checked)}
            />{" "}
            Réponse approfondie (Sonnet, plus lent et plus cher)
          </label>
          <button disabled={!enabled || busy || !question.trim()}>
            Consulter les références
          </button>
        </form>
      </details>
      {!enabled && (
        <p className="muted">Le créateur du lobby choisit d’abord une base.</p>
      )}
      {(error || query.error) && (
        <p role="alert" className="alert">
          {error || query.error?.message}
        </p>
      )}
      <div
        className="knowledge-results"
        aria-live="polite"
        aria-relevant="additions text"
      >
        {!query.data?.items.length && (
          <p className="muted">
            Les questions détectées et leurs sources apparaîtront ici pendant
            que la transcription continue.
          </p>
        )}
        {query.data?.items.map((job) => (
          <article
            className="knowledge-card"
            key={job.id}
            data-knowledge-id={job.id}
          >
            <div className="utterance-meta">
              <span className="badge">
                {job.agent === "lore"
                  ? "Agent lore"
                  : job.agent.startsWith("transcript")
                    ? "Relecture de la table"
                    : "Agent règles"}
              </span>
              <span>
                {job.utterance_id
                  ? "Question détectée à l’oral"
                  : job.asker
                    ? `Question de ${job.asker}`
                    : "Question écrite"}
              </span>
            </div>
            <h3>{job.question}</h3>
            {["queued", "running"].includes(job.status) && (
              <p role="status">Recherche des références en cours…</p>
            )}
            {job.status === "error" && (
              <p>
                La base est momentanément indisponible. La transcription
                continue.
              </p>
            )}
            {job.result && (
              <>
                <p className="knowledge-answer">{job.result.answer}</p>
                <p className="muted">
                  {job.result.method === "local_llm"
                    ? `Synthèse IA locale · ${job.result.model}`
                    : job.result.method === "cloud_llm"
                      ? `Réponse IA appuyée sur la base · ${job.result.model}`
                      : job.result.method === "llm_knowledge"
                        ? `Connaissances de l’IA (hors base, à vérifier) · ${job.result.model}`
                        : job.result.method === "not_found"
                          ? "Aucune source suffisante retrouvée"
                          : "Extraits réels de la base · sans génération IA"}
                </p>
                {job.result.citations.map((citation) => (
                  <details key={citation.id}>
                    <summary>
                      {citation.title} · {citation.language.toUpperCase()}
                    </summary>
                    <blockquote>{citation.excerpt}</blockquote>
                    <a
                      href={citation.source_url}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      Voir la source de cette édition ↗
                    </a>
                  </details>
                ))}
              </>
            )}
          </article>
        ))}
      </div>
      {query.data?.base && (
        <details className="muted">
          <summary>Source, édition et attribution</summary>
          <p>{query.data.base.attribution}</p>
          <a
            href={query.data.base.repository}
            target="_blank"
            rel="noopener noreferrer"
          >
            {query.data.base.name} · {query.data.base.content_license}
          </a>
        </details>
      )}
    </aside>
  );
}
