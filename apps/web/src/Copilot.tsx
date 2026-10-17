import { useEffect, useState } from "react";
import * as Dialog from "@radix-ui/react-dialog";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type Session } from "./api";
import { Icon } from "./RpgUI";

type Source = {
  kind: "utterance" | "document" | "memory";
  id: string;
  revision: string;
  line_start?: number;
  line_end?: number;
  label?: string;
  text?: string;
};
type Memory = {
  id: string;
  version: number;
  title: string;
  body: string;
  kind: string;
  status: string;
  visibility: string;
  recipient_ids?: string[];
  aliases: string[];
  sources: Source[];
  stale?: boolean;
};
type Draft = Omit<Memory, "id" | "version"> & { id?: string; version?: number };
type SceneItem = {
  id: string;
  title: string;
  details: string;
  source: {
    document_title: string;
    line_start: number;
    line_end: number;
    revision: string;
  };
  discovered?: boolean;
  kind?: string;
};
type Proposal = {
  id: string;
  title: string;
  body: string;
  kind: string;
  memory_kind?: string;
  sources: Source[];
  reason: string;
  decision?: string;
};
type Recap = {
  status: string;
  stale?: boolean;
  note?: string;
  coverage?: { included: number; total: number; partial: boolean };
  summary?: { id: string; text: string; sources: Source[] }[];
  proposals?: Proposal[];
  next?: SceneItem[];
};
type State = {
  version: number;
  quiet: boolean;
  scene: SceneItem | null;
  scene_origin: string;
  brief: { people: SceneItem[]; clues: SceneItem[]; questions: SceneItem[] };
  upcoming: SceneItem[];
  suggestions: Proposal[];
  recap: Recap | null;
  recap_version: number;
  transcript_count: number;
};
type Help = {
  method: string;
  note: string;
  not_found: boolean;
  facts: { title: string; text: string; status: string; sources: Source[] }[];
  ideas: { title: string; text: string }[];
  current_scene: SceneItem | null;
  upcoming: SceneItem[];
};
const kinds: Record<string, string> = {
  fact: "Fait",
  npc: "Personnage",
  place: "Lieu",
  object: "Objet",
  promise: "Promesse",
  decision: "Décision",
  thread: "Fil ouvert",
  lexicon: "Lexique",
};
const statusNames: Record<string, string> = {
  rumor: "À vérifier / rumeur",
  confirmed: "Confirmé par le MD",
  rejected: "Écarté",
  stale: "Source à actualiser",
};
const fresh = (kind = "fact"): Draft => ({
  title: "",
  body: "",
  kind,
  status: "rumor",
  visibility: "gm",
  recipient_ids: [],
  aliases: [],
  sources: [],
});
const refs = (sources: Source[]) =>
  sources.map(({ kind, id, revision, line_start, line_end }) => ({
    kind,
    id,
    revision,
    ...(line_start ? { line_start } : {}),
    ...(line_end ? { line_end } : {}),
  }));

function Sources({ items }: { items: Source[] }) {
  if (!items.length)
    return (
      <p className="muted">
        Note saisie par le MD · aucune déduction automatique.
      </p>
    );
  return (
    <details className="copilot-sources">
      <summary>{items.length} source(s) · vérifier les éléments</summary>
      {items.map((s, i) => (
        <blockquote key={`${s.id}:${i}`}>
          <small>
            {s.label ||
              (s.kind === "utterance"
                ? "Réplique"
                : s.kind === "document"
                  ? "Document"
                  : "Mémoire")}{" "}
            · réf. {s.revision.slice(0, 8)}
            {s.line_start ? ` · lignes ${s.line_start}–${s.line_end}` : ""}
          </small>
          {s.text && <p>{s.text}</p>}
        </blockquote>
      ))}
    </details>
  );
}
function SceneSource({ item }: { item: SceneItem }) {
  return (
    <small className="muted">
      {item.source.document_title} · lignes {item.source.line_start}–
      {item.source.line_end}
    </small>
  );
}

export function HelpLauncher({
  session,
  ready = false,
}: {
  session: Session;
  ready?: boolean;
}) {
  const [open, setOpen] = useState(false),
    [intent, setIntent] = useState("retrieve"),
    [question, setQuestion] = useState("");
  const [answer, setAnswer] = useState<Help | null>(null),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false);
  const [local, setLocal] = useState<{
    answer: string;
    model: string | null;
    evidence: { id: string; text: string }[];
  } | null>(null);
  return (
    <Dialog.Root
      open={open}
      onOpenChange={(value) => {
        setOpen(value);
        if (!value) {
          setAnswer(null);
          setLocal(null);
          setError("");
        }
      }}
    >
      <Dialog.Trigger asChild>
        <button className="help-launcher">
          <Icon name="compass" size={17} />
          Aide-moi maintenant
        </button>
      </Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Overlay className="dialog-overlay" />
        <Dialog.Content className="dialog-content help-dialog">
          <Dialog.Title>De quoi avez-vous besoin ?</Dialog.Title>
          <Dialog.Description>
            Un appui pour votre prochaine décision. Les sources et les idées
            restent distinctes.
          </Dialog.Description>
          <div className="copilot-intents">
            {[
              ["retrieve", "Retrouver une information"],
              ["prepare", "Préparer la suite"],
              ["improvise", "Improviser"],
            ].map(([key, label]) => (
              <button
                className={intent === key ? "" : "subtle"}
                aria-pressed={intent === key}
                key={key}
                disabled={busy}
                onClick={() => {
                  setIntent(key);
                  setAnswer(null);
                  setLocal(null);
                }}
              >
                {label}
              </button>
            ))}
          </div>
          <form
            onSubmit={async (e) => {
              e.preventDefault();
              setBusy(true);
              setError("");
              setAnswer(null);
              setLocal(null);
              try {
                setAnswer(
                  await api<Help>(
                    `/sessions/${session.id}/copilot/help`,
                    "POST",
                    { intent, question },
                  ),
                );
              } catch (e) {
                setError((e as Error).message);
              } finally {
                setBusy(false);
              }
            }}
          >
            <label>
              Votre besoin
              <textarea
                aria-label="Votre besoin"
                value={question}
                maxLength={2000}
                onChange={(e) => setQuestion(e.target.value)}
                placeholder={
                  intent === "retrieve"
                    ? "Que sait Néra ? Quelle promesse avons-nous faite ?"
                    : "Un obstacle, un PNJ ou une situation à préparer…"
                }
              />
            </label>
            <button
              disabled={busy || (intent === "retrieve" && !question.trim())}
            >
              {busy ? "Recherche dans vos sources…" : "Consulter mon assistant"}
            </button>
          </form>
          {error && (
            <p role="alert" className="alert">
              {error}
            </p>
          )}
          {answer && (
            <div className="help-results">
              <p className="muted">
                Recherche documentaire locale · aucun document privé envoyé au
                fournisseur.
              </p>
              {answer.not_found && (
                <p className="empty">
                  Aucune information suffisamment pertinente retrouvée. Précisez
                  le nom, le lieu ou ajoutez une note.
                </p>
              )}
              {answer.facts.length > 0 && <h3>Éléments retrouvés</h3>}
              {answer.facts.map((fact, i) => (
                <article className="knowledge-card" key={i}>
                  <span className="badge">
                    {statusNames[fact.status] ||
                      (fact.status === "utterance"
                        ? "Propos rapportés"
                        : "Document")}
                  </span>
                  <h4>{fact.title}</h4>
                  <p className="knowledge-answer">{fact.text}</p>
                  <Sources items={fact.sources} />
                </article>
              ))}
              {intent === "prepare" && (
                <>
                  <h3>À préparer ensuite</h3>
                  {answer.current_scene && (
                    <p>
                      Scène actuelle :{" "}
                      <strong>{answer.current_scene.title}</strong>
                    </p>
                  )}
                  {answer.upcoming.length ? (
                    answer.upcoming.map((item) => (
                      <article className="knowledge-card" key={item.id}>
                        <h4>{item.title}</h4>
                        <p className="knowledge-answer">{item.details}</p>
                        <SceneSource item={item} />
                      </article>
                    ))
                  ) : (
                    <p>
                      Aucun préparatif structuré retrouvé. Complétez le scénario
                      ou choisissez sa scène.
                    </p>
                  )}
                </>
              )}
              {answer.ideas.length > 0 && (
                <>
                  <h3>Pistes d’improvisation · à votre choix</h3>
                  <p className="muted">
                    Ces propositions sont des canevas, sans génération IA. Elles
                    ne font pas partie du scénario.
                  </p>
                  {answer.ideas.map((idea) => (
                    <article
                      className="knowledge-card idea-card"
                      key={idea.title}
                    >
                      <h4>{idea.title}</h4>
                      <p>{idea.text}</p>
                    </article>
                  ))}
                  {ready && (
                    <>
                      <p className="muted">
                        Pour une variation générée, l’IA du fournisseur
                        utilisera uniquement les répliques partagées et votre
                        demande ci-dessus.
                      </p>
                      <button
                        className="subtle"
                        disabled={busy}
                        onClick={async () => {
                          setBusy(true);
                          setError("");
                          try {
                            setLocal(
                              await api(
                                `/sessions/${session.id}/assistant`,
                                "POST",
                                {
                                  question:
                                    `Propose trois idées d’improvisation, explicitement distinctes des faits cités. ${question}`.slice(
                                      0,
                                      2000,
                                    ),
                                },
                              ),
                            );
                          } catch (e) {
                            setError((e as Error).message);
                          } finally {
                            setBusy(false);
                          }
                        }}
                      >
                        Demander une variation à l’IA locale
                      </button>
                    </>
                  )}
                </>
              )}
              {local && (
                <article className="knowledge-card idea-card">
                  <span className="badge">
                    Proposition IA · {local.model || "modèle non annoncé"}
                  </span>
                  <p className="knowledge-answer">{local.answer}</p>
                  <details>
                    <summary>Répliques utilisées</summary>
                    {local.evidence.map((s) => (
                      <blockquote key={s.id}>{s.text}</blockquote>
                    ))}
                  </details>
                </article>
              )}
            </div>
          )}
          <Dialog.Close asChild>
            <button className="subtle dialog-close" aria-label="Fermer l’aide">
              Fermer
            </button>
          </Dialog.Close>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

function MemoryEditor({
  session,
  initial,
  close,
  saved,
}: {
  session: Session;
  initial: Draft;
  close: () => void;
  saved: () => Promise<unknown>;
}) {
  const [draft, setDraft] = useState(initial),
    [clientId] = useState(() => crypto.randomUUID());
  const [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [previewPerson, setPreviewPerson] = useState("");
  const [preview, setPreview] = useState<{
    visible: boolean;
    item: { title: string; body: string; status: string } | null;
  } | null>(null);
  const players = session.participants.filter((p) => p.is_player);
  const payload = () => ({
    title: draft.title,
    body: draft.body,
    kind: draft.kind,
    status: draft.status,
    visibility: draft.visibility,
    recipient_ids: draft.visibility === "selected" ? draft.recipient_ids : [],
    aliases:
      draft.kind === "lexicon"
        ? draft.aliases.filter((alias) => alias.trim())
        : [],
    sources: refs(draft.sources),
  });
  const change = (next: Partial<Draft>) => {
    setDraft({ ...draft, ...next });
    setPreview(null);
  };
  return (
    <Dialog.Root
      open
      onOpenChange={(v) => {
        if (!v && !busy) close();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className="dialog-overlay" />
        <Dialog.Content className="dialog-content memory-editor">
          <Dialog.Title>
            {draft.id ? "Réviser une note" : "Garder une information"}
          </Dialog.Title>
          <Dialog.Description>
            Vérifiez le contenu, son statut et ses destinataires avant
            d’enregistrer.
          </Dialog.Description>
          <form
            onSubmit={async (e) => {
              e.preventDefault();
              setBusy(true);
              setError("");
              try {
                await api(
                  `/sessions/${session.id}/copilot/memories${draft.id ? `/${draft.id}` : ""}`,
                  draft.id ? "PATCH" : "POST",
                  {
                    ...payload(),
                    ...(draft.id
                      ? { expected_version: draft.version }
                      : { client_id: clientId }),
                  },
                );
                await saved();
                close();
              } catch (e) {
                setError((e as Error).message);
              } finally {
                setBusy(false);
              }
            }}
          >
            <label>
              Titre de la note
              <input
                required
                maxLength={160}
                value={draft.title}
                onChange={(e) => change({ title: e.target.value })}
              />
            </label>
            <label>
              Contenu vérifié
              <textarea
                required
                maxLength={6000}
                aria-label="Contenu vérifié"
                value={draft.body}
                onChange={(e) => change({ body: e.target.value })}
              />
            </label>
            <div className="editor-grid">
              <label>
                Nature
                <select
                  aria-label="Nature"
                  value={draft.kind}
                  onChange={(e) =>
                    change({ kind: e.target.value, aliases: [] })
                  }
                >
                  {Object.entries(kinds).map(([v, l]) => (
                    <option value={v} key={v}>
                      {l}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                Statut de l’information
                <select
                  aria-label="Statut de l’information"
                  value={draft.status}
                  onChange={(e) => change({ status: e.target.value })}
                >
                  {Object.entries(statusNames)
                    .filter(([k]) => k !== "stale")
                    .map(([v, l]) => (
                      <option key={v} value={v}>
                        {l}
                      </option>
                    ))}
                </select>
              </label>
            </div>
            {draft.kind === "lexicon" && (
              <>
                <label>
                  Formes à corriger (séparées par une virgule)
                  <input
                    value={draft.aliases.join(", ")}
                    maxLength={1200}
                    onChange={(e) =>
                      change({
                        aliases: e.target.value.split(",").map((x) => x.trim()),
                      })
                    }
                    placeholder="Nera, Neira"
                  />
                </label>
                <p className="muted">
                  Le titre est la graphie correcte. Seuls les termes confirmés
                  et partagés à toute la table corrigent les nouvelles
                  répliques. Le texte ASR brut reste conservé.
                </p>
              </>
            )}
            <Sources items={draft.sources} />
            <label>
              Qui peut lire cette note ?
              <select
                aria-label="Qui peut lire cette note ?"
                value={draft.visibility}
                onChange={(e) =>
                  change({ visibility: e.target.value, recipient_ids: [] })
                }
              >
                <option value="gm">MD uniquement</option>
                <option value="table">Tous les joueurs de la campagne</option>
                <option value="selected">Certains joueurs</option>
              </select>
            </label>
            {draft.visibility === "selected" && (
              <fieldset>
                <legend>Destinataires de la note</legend>
                {players.map((p) => (
                  <label className="check" key={p.person.id}>
                    <input
                      type="checkbox"
                      checked={
                        draft.recipient_ids?.includes(p.person.id) || false
                      }
                      onChange={(e) =>
                        change({
                          recipient_ids: e.target.checked
                            ? [...(draft.recipient_ids || []), p.person.id]
                            : (draft.recipient_ids || []).filter(
                                (id) => id !== p.person.id,
                              ),
                        })
                      }
                    />
                    {p.person.display_name}
                  </label>
                ))}
              </fieldset>
            )}
            <details className="share-preview">
              <summary>Vérifier la vue d’un joueur avant publication</summary>
              <label>
                Joueur à prévisualiser
                <select
                  aria-label="Joueur à prévisualiser"
                  value={previewPerson}
                  onChange={(e) => {
                    setPreviewPerson(e.target.value);
                    setPreview(null);
                  }}
                >
                  <option value="">Choisir un joueur</option>
                  {players.map((p) => (
                    <option key={p.person.id} value={p.person.id}>
                      {p.person.display_name}
                    </option>
                  ))}
                </select>
              </label>
              <button
                type="button"
                className="subtle"
                disabled={
                  busy ||
                  !previewPerson ||
                  !draft.title.trim() ||
                  !draft.body.trim()
                }
                onClick={async () => {
                  setBusy(true);
                  setError("");
                  try {
                    setPreview(
                      await api(
                        `/sessions/${session.id}/copilot/preview`,
                        "POST",
                        { person_id: previewPerson, memory: payload() },
                      ),
                    );
                  } catch (e) {
                    setError((e as Error).message);
                  } finally {
                    setBusy(false);
                  }
                }}
              >
                Afficher l’aperçu joueur
              </button>
              {preview &&
                (preview.visible && preview.item ? (
                  <article className="knowledge-card">
                    <span className="badge">
                      {statusNames[preview.item.status]}
                    </span>
                    <h4>{preview.item.title}</h4>
                    <p className="knowledge-answer">{preview.item.body}</p>
                    <small>
                      Les extraits privés des sources restent masqués.
                    </small>
                  </article>
                ) : (
                  <p>Ce joueur ne verra pas cette note.</p>
                ))}
            </details>
            {error && (
              <p role="alert" className="alert">
                {error}
              </p>
            )}
            <div className="editor-actions">
              <button
                disabled={
                  busy ||
                  (draft.visibility === "selected" &&
                    !draft.recipient_ids?.length)
                }
              >
                {busy ? "Enregistrement…" : "Enregistrer la note"}
              </button>
              <button
                type="button"
                className="subtle"
                disabled={busy}
                onClick={close}
              >
                Annuler
              </button>
            </div>
          </form>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

function RecapReview({
  draft,
  version,
  busy,
  approve,
}: {
  draft: Recap;
  version: number;
  busy: boolean;
  approve: (
    notes: { id: string; title: string; body: string }[],
    version: number,
  ) => void;
}) {
  const [selected, setSelected] = useState<string[]>([]),
    [edits, setEdits] = useState<
      Record<string, { title: string; body: string }>
    >({});
  if (draft.stale)
    return (
      <p className="alert">
        Les sources ont changé. Préparez un nouveau bilan avant de le valider.
      </p>
    );
  return (
    <>
      <p className="muted">{draft.note}</p>
      {draft.coverage && (
        <p className={draft.coverage.partial ? "alert" : "muted"}>
          {draft.coverage.included} répliques prises en compte sur{" "}
          {draft.coverage.total}.
          {draft.coverage.partial &&
            " Bilan partiel : certaines répliques sont indisponibles ou dépassent la fenêtre de 1 000 répliques."}
        </p>
      )}
      <h3>Le fil de la séance</h3>
      <p className="muted">
        Extraits répartis dans la séance, à relire avant utilisation.
      </p>
      {draft.summary?.map((s) => (
        <blockquote key={s.id}>
          <p>{s.text}</p>
          <Sources items={s.sources} />
        </blockquote>
      ))}
      <h3>À conserver dans la mémoire</h3>
      <p className="muted">
        Seules les notes cochées seront confirmées. Elles resteront privées aux
        MD.
      </p>
      {!draft.proposals?.length && (
        <p>
          Aucune promesse, décision ou question ouverte repérée automatiquement.
        </p>
      )}
      {draft.proposals?.map((p) => (
        <article className="knowledge-card" key={p.id}>
          {draft.status === "draft" && (
            <label className="check">
              <input
                type="checkbox"
                checked={selected.includes(p.id)}
                onChange={(e) =>
                  setSelected(
                    e.target.checked
                      ? [...selected, p.id]
                      : selected.filter((id) => id !== p.id),
                  )
                }
              />
              Conserver cette {kinds[p.kind]?.toLowerCase() || "note"}
            </label>
          )}
          {selected.includes(p.id) ? (
            <>
              <label>
                Titre à confirmer
                <input
                  maxLength={160}
                  required
                  value={edits[p.id]?.title ?? p.title}
                  onChange={(e) =>
                    setEdits({
                      ...edits,
                      [p.id]: {
                        title: e.target.value,
                        body: edits[p.id]?.body ?? p.body,
                      },
                    })
                  }
                />
              </label>
              <label>
                Texte à confirmer
                <textarea
                  maxLength={6000}
                  required
                  aria-label="Texte à confirmer"
                  value={edits[p.id]?.body ?? p.body}
                  onChange={(e) =>
                    setEdits({
                      ...edits,
                      [p.id]: {
                        title: edits[p.id]?.title ?? p.title,
                        body: e.target.value,
                      },
                    })
                  }
                />
              </label>
            </>
          ) : (
            <p>{p.body}</p>
          )}
          <Sources items={p.sources} />
        </article>
      ))}
      <h3>Pour la prochaine séance</h3>
      {draft.next?.map((item) => (
        <article className="knowledge-card" key={item.id}>
          <h4>{item.title}</h4>
          <p className="knowledge-answer">{item.details}</p>
          <SceneSource item={item} />
        </article>
      ))}
      {draft.status === "draft" ? (
        <button
          disabled={
            busy ||
            selected.some(
              (id) =>
                !(
                  edits[id]?.title ??
                  draft.proposals?.find((p) => p.id === id)?.title
                )?.trim() ||
                !(
                  edits[id]?.body ??
                  draft.proposals?.find((p) => p.id === id)?.body
                )?.trim(),
            )
          }
          onClick={() =>
            approve(
              selected.map((id) => {
                const p = draft.proposals!.find((p) => p.id === id)!;
                return {
                  id,
                  title: edits[id]?.title ?? p.title,
                  body: edits[id]?.body ?? p.body,
                };
              }),
              version,
            )
          }
        >
          Valider le bilan · {selected.length} note(s)
        </button>
      ) : (
        <p role="status" className="recap-approved">
          <Icon name="shield" />
          Bilan validé par le MD. Les notes sélectionnées ont rejoint la mémoire
          privée.
        </p>
      )}
    </>
  );
}

export function CopilotPanel({
  session,
  personId,
}: {
  session: Session;
  personId: string;
}) {
  const client = useQueryClient();
  const [search, setSearch] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => setSearchQuery(search.trim()), 250);
    return () => clearTimeout(timer);
  }, [search]);
  const state = useQuery({
    queryKey: ["copilot", session.id, personId, session.can_manage],
    queryFn: () => api<State>(`/sessions/${session.id}/copilot`),
    enabled: session.can_manage,
    refetchInterval: 5000,
  });
  const notes = useQuery({
    queryKey: [
      "memories",
      session.id,
      personId,
      session.can_manage,
      searchQuery,
    ],
    queryFn: () =>
      api<{ items: Memory[]; limit: number }>(
        `/sessions/${session.id}/copilot/memories${searchQuery ? `?q=${encodeURIComponent(searchQuery)}` : ""}`,
      ),
    refetchInterval: 5000,
  });
  const [view, setView] = useState("scene"),
    [editing, setEditing] = useState<Draft | null>(null);
  const [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const data = state.error ? undefined : state.data;
  async function refresh() {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["copilot", session.id] }),
      client.invalidateQueries({ queryKey: ["memories", session.id] }),
    ]);
  }
  async function run(work: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await work();
      await refresh();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const decide = (p: Proposal, action: string) =>
    run(() =>
      api(`/sessions/${session.id}/copilot/suggestions/${p.id}`, "POST", {
        expected_version: data!.version,
        action,
      }),
    );
  const list = (notes.error ? [] : notes.data?.items || []).filter(
    (n) => view !== "lexicon" || n.kind === "lexicon",
  );
  return (
    <section
      className="panel copilot-panel"
      aria-label={
        session.can_manage ? "Assistant privé du MD" : "Informations partagées"
      }
    >
      <p className="eyebrow">
        {session.can_manage
          ? "Votre second regard sur la partie"
          : "Ce que votre table partage avec vous"}
      </p>
      <div className="title-row">
        <div>
          <h2>
            {session.can_manage ? "Assistant du MD" : "Mémoire de campagne"}
          </h2>
          <p className="muted">
            {session.can_manage
              ? "Des sources, des pistes et votre décision finale."
              : "Les secrets et les sources documentaires privées du MD restent masqués."}
          </p>
        </div>
        {session.can_manage && (
          <button
            onClick={() =>
              setEditing(fresh(view === "lexicon" ? "lexicon" : "fact"))
            }
          >
            <Icon name="plus" size={16} />
            Nouvelle note
          </button>
        )}
      </div>
      {session.can_manage && (
        <nav className="copilot-tabs" aria-label="Outils de l’assistant">
          {[
            ["scene", "Briefing de scène"],
            ["memory", "Mémoire"],
            ["lexicon", "Lexique"],
            ["recap", "Bilan de séance"],
          ].map(([v, l]) => (
            <button
              key={v}
              className={view === v ? "" : "subtle"}
              aria-pressed={view === v}
              onClick={() => setView(v)}
            >
              {l}
            </button>
          ))}
        </nav>
      )}
      {(error || state.error || notes.error) && (
        <p role="alert" className="alert">
          {error || state.error?.message || notes.error?.message}
        </p>
      )}
      {session.can_manage && state.isPending && (
        <p role="status">Ouverture des notes du MD…</p>
      )}
      {session.can_manage && view === "scene" && data && (
        <>
          <div className="copilot-scene-grid">
            <article className="current-scene knowledge-card">
              <span className="badge">
                {data.scene_origin === "confirmed"
                  ? "Scène confirmée par le MD"
                  : "Scène supposée · à vérifier"}
              </span>
              <h3>{data.scene?.title || "Scène à préciser"}</h3>
              <p className="knowledge-answer">
                {data.scene?.details
                  .split(/\n#{3,6}\s/)[0]
                  .replace(/^##\s[^\n]*\n?/, "") ||
                  "Choisissez une scène dans l’onglet Scénario ou poursuivez la transcription."}
              </p>
              {data.scene && <SceneSource item={data.scene} />}
            </article>
            <div>
              <h3>Qui est présent ?</h3>
              {data.brief.people.length ? (
                data.brief.people.map((p) => (
                  <article className="knowledge-card" key={p.id}>
                    <h4>{p.title}</h4>
                    <p>{p.details}</p>
                    <SceneSource item={p} />
                  </article>
                ))
              ) : (
                <p className="muted">
                  Aucun PNJ explicitement structuré. Ajoutez une rubrique « ###
                  PNJ : nom » dans le scénario.
                </p>
              )}
              <h3>Indices à suivre</h3>
              {data.brief.clues.length ? (
                data.brief.clues.map((clue) => (
                  <article className="knowledge-card" key={clue.id}>
                    <label className="check">
                      <input
                        type="checkbox"
                        checked={!!clue.discovered}
                        disabled={busy}
                        onChange={(e) => {
                          const selected = data.brief.clues
                            .filter((c) => c.discovered)
                            .map((c) => c.id);
                          void run(() =>
                            api(
                              `/sessions/${session.id}/copilot/preferences`,
                              "PATCH",
                              {
                                expected_version: data.version,
                                discovered: e.target.checked
                                  ? [...selected, clue.id]
                                  : selected.filter((id) => id !== clue.id),
                              },
                            ),
                          );
                        }}
                      />
                      {clue.discovered ? "Découvert" : "À découvrir"} ·{" "}
                      {clue.title}
                    </label>
                    <p>{clue.details}</p>
                    <SceneSource item={clue} />
                  </article>
                ))
              ) : (
                <p className="muted">
                  Ajoutez des rubriques « ### Indice : titre » pour suivre leur
                  découverte.
                </p>
              )}
            </div>
          </div>
          <h3>Les prochains événements possibles</h3>
          <div className="preparation-grid">
            {data.upcoming.map((item) => (
              <article className="knowledge-card" key={item.id}>
                <span className="badge">
                  {{ test: "Test", event: "Événement", encounter: "Rencontre" }[
                    item.kind || ""
                  ] || "Préparatif"}
                </span>
                <h4>{item.title}</h4>
                <p className="knowledge-answer">{item.details}</p>
                <SceneSource item={item} />
              </article>
            ))}
          </div>
          <div className="title-row">
            <h3>À portée de main</h3>
            <label className="check">
              <input
                type="checkbox"
                checked={data.quiet}
                disabled={busy}
                onChange={(e) =>
                  void run(() =>
                    api(
                      `/sessions/${session.id}/copilot/preferences`,
                      "PATCH",
                      {
                        expected_version: data.version,
                        quiet: e.target.checked,
                      },
                    ),
                  )
                }
              />
              Mode discret
            </label>
          </div>
          {data.quiet ? (
            <p className="muted">
              Les suggestions sont masquées. La transcription continue.
            </p>
          ) : (
            !data.suggestions.length && (
              <p className="muted">
                Aucune suggestion utile pour le moment. {data.transcript_count}{" "}
                répliques récentes consultées.
              </p>
            )
          )}
          {data.suggestions.map((p) => (
            <article className="knowledge-card suggestion-card" key={p.id}>
              <span className="badge">
                {p.decision === "accept"
                  ? "Gardé sous la main"
                  : p.kind === "memory"
                    ? "Note à vérifier"
                    : "Rappel documentaire"}
              </span>
              <h4>{p.title}</h4>
              <p className="knowledge-answer">{p.body}</p>
              <p className="suggestion-reason">{p.reason}</p>
              <Sources items={p.sources} />
              <div className="chips">
                {p.kind === "memory" ? (
                  <button
                    disabled={busy}
                    onClick={() => {
                      setEditing({
                        ...fresh(p.memory_kind),
                        title: p.title,
                        body: p.body,
                        sources: p.sources,
                      });
                      void decide(p, "accept");
                    }}
                  >
                    Vérifier et mémoriser
                  </button>
                ) : (
                  <button
                    className="subtle"
                    disabled={busy || p.decision === "accept"}
                    onClick={() => void decide(p, "accept")}
                  >
                    Garder sous la main
                  </button>
                )}
                <button
                  className="subtle"
                  disabled={busy}
                  onClick={() => void decide(p, "later")}
                >
                  Plus tard · 10 min
                </button>
                <button
                  className="subtle"
                  disabled={busy}
                  onClick={() => void decide(p, "dismiss")}
                >
                  Ignorer
                </button>
              </div>
            </article>
          ))}
        </>
      )}
      {(!session.can_manage || view === "memory" || view === "lexicon") && (
        <>
          <label>
            Rechercher dans la mémoire de campagne
            <input
              value={search}
              maxLength={200}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Un nom, un lieu, une promesse…"
            />
          </label>
          {view === "lexicon" && (
            <p className="muted">
              Les corrections validées s’appliquent aux nouvelles répliques
              automatiques, côté site. Les corrections humaines et le texte ASR
              brut sont préservés.
            </p>
          )}
          {notes.isPending ? (
            <p role="status">Lecture de la mémoire…</p>
          ) : (
            !list.length && (
              <p className="empty">
                {session.can_manage
                  ? "Aucune note correspondante. Ajoutez une information ou validez une proposition de bilan."
                  : "Le MD n’a partagé aucune note correspondante avec vous."}
              </p>
            )
          )}
          {list.map((n) => (
            <article className="knowledge-card memory-card" key={n.id}>
              <div className="chips">
                <span className="badge">{kinds[n.kind]}</span>
                <span className="badge">{statusNames[n.status]}</span>
                {session.can_manage && (
                  <span className="badge">
                    {n.visibility === "gm"
                      ? "Privé MD"
                      : n.visibility === "table"
                        ? "Campagne"
                        : "Joueurs choisis"}
                  </span>
                )}
              </div>
              <h3>{n.title}</h3>
              <p className="knowledge-answer">{n.body}</p>
              {n.aliases.length > 0 && (
                <p className="muted">
                  Formes corrigées : {n.aliases.join(", ")}
                </p>
              )}
              {session.can_manage && (
                <>
                  <Sources items={n.sources} />
                  {!n.stale && (
                    <button
                      className="subtle"
                      disabled={busy}
                      onClick={() => setEditing(n)}
                    >
                      Réviser / partager
                    </button>
                  )}
                  <button
                    className="subtle danger"
                    disabled={busy}
                    onClick={() =>
                      void run(() =>
                        api(
                          `/sessions/${session.id}/copilot/memories/${n.id}?expected_version=${n.version}`,
                          "DELETE",
                        ),
                      )
                    }
                  >
                    Supprimer la note
                  </button>
                </>
              )}
            </article>
          ))}
          <p className="muted">
            Jusqu’à {notes.data?.limit || 200} notes récentes de la campagne.
          </p>
        </>
      )}
      {session.can_manage && view === "recap" && (
        <>
          <h3>Clore la séance, préparer la suivante</h3>
          <p className="muted">
            Le bilan propose des extraits et des notes. Aucune proposition ne
            rejoint la mémoire avant votre validation.
          </p>
          <button
            disabled={busy}
            onClick={() =>
              void run(() =>
                api(`/sessions/${session.id}/copilot/recap`, "POST"),
              )
            }
          >
            {busy
              ? "Préparation…"
              : data?.recap
                ? "Préparer un nouveau bilan"
                : "Préparer le bilan"}
          </button>
          {data?.recap && (
            <RecapReview
              key={data.recap_version}
              draft={data.recap}
              version={data.recap_version}
              busy={busy}
              approve={(selected, version) =>
                void run(() =>
                  api(`/sessions/${session.id}/copilot/recap/approve`, "POST", {
                    expected_version: version,
                    notes: selected,
                  }),
                )
              }
            />
          )}
        </>
      )}
      {editing && session.can_manage && (
        <MemoryEditor
          session={session}
          initial={editing}
          close={() => setEditing(null)}
          saved={refresh}
        />
      )}
    </section>
  );
}
