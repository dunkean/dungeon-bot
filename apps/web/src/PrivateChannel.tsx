import { useState } from "react";
import * as Dialog from "@radix-ui/react-dialog";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type Session } from "./api";
import { usePlugins } from "./Plugins";
import { PrivateMessages } from "./PrivateMessages";

type PrivateQuestion = {
  id: string;
  person_id: string;
  question: string;
  agent: string;
  status: string;
  created_at: string;
  result: {
    answer: string;
    method: string;
    citations: {
      id: string;
      title: string;
      excerpt: string;
      source_url: string;
    }[];
  } | null;
};
type MessagePreview = {
  id: string;
  sender_person_id: string;
  body: string;
  read_at: string | null;
};

export function PrivateChannel({
  session,
  personId,
  muted = false,
  onToggleCapture,
}: {
  session: Session;
  personId: string;
  muted?: boolean;
  onToggleCapture?: () => void;
}) {
  const client = useQueryClient();
  const plugins = usePlugins(session.id);
  const enabled = (id: string) =>
    !!plugins.data?.items.some((p) => p.id === id && p.enabled);
  const knowledgeEnabled = enabled("knowledge");
  const messagesEnabled = enabled("private-messages");
  const [mode, setMode] = useState<"agent" | "messages" | null>(null);
  const [question, setQuestion] = useState("");
  const [deep, setDeep] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [recipient, setRecipient] = useState("");
  const path = `/sessions/${session.id}/knowledge/private-questions`;
  const questions = useQuery({
    queryKey: ["private-questions", session.id, personId],
    queryFn: () => api<{ items: PrivateQuestion[] }>(path),
    enabled: knowledgeEnabled,
    refetchInterval: 2000,
  });
  const messages = useQuery({
    queryKey: ["private-messages", session.id, personId, null],
    queryFn: () =>
      api<{ items: MessagePreview[]; unread: number }>(
        `/sessions/${session.id}/private-messages`,
      ),
    enabled: messagesEnabled,
    refetchInterval: 2000,
  });
  const name = (id: string) =>
    session.participants.find((p) => p.person.id === id)?.person.display_name ||
    "Participant";
  const latestQuestion = questions.data?.items[0];
  const latestMessage = messages.data?.items
    .filter((m) => m.sender_person_id !== personId && !m.read_at)
    .at(-1);
  if (!knowledgeEnabled && !messagesEnabled && !onToggleCapture) return null;
  return (
    <Dialog.Root
      open={mode !== null}
      onOpenChange={(open) => {
        if (!open) setMode(null);
      }}
    >
      <div className="private-channel" aria-label="Échanges hors conversation">
        {onToggleCapture && (
          <button
            className="subtle personal-mic-pause"
            aria-pressed={muted}
            onClick={onToggleCapture}
          >
            {muted
              ? "Reprendre mon enregistrement"
              : "Mettre mon enregistrement en pause"}
          </button>
        )}
        {knowledgeEnabled && (
          <button className="subtle" onClick={() => setMode("agent")}>
            Question à l’agent
            {session.can_manage &&
              !!questions.data?.items.length &&
              ` (${questions.data.items.length})`}
          </button>
        )}
        {messagesEnabled && (
          <button
            className="subtle"
            onClick={() => {
              setRecipient("");
              setMode("messages");
            }}
          >
            {session.can_manage ? "Messages privés" : "Message au MD"}
            {!!messages.data?.unread && ` (${messages.data.unread})`}
          </button>
        )}
        {(knowledgeEnabled || messagesEnabled) && (
          <span>Privé · conservé · visible du MD</span>
        )}
      </div>
      {session.can_manage && (latestQuestion || latestMessage) && (
        <aside className="private-inbox" aria-label="Échanges privés du MD">
          {latestQuestion && (
            <button className="agent-notice" onClick={() => setMode("agent")}>
              <strong>Agent privé · {name(latestQuestion.person_id)}</strong>
              <span>{latestQuestion.question}</span>
              <small>
                {latestQuestion.result
                  ? "Réponse disponible"
                  : latestQuestion.status === "error"
                    ? "Réponse indisponible"
                    : "En cours"}
              </small>
            </button>
          )}
          {latestMessage && (
            <button
              className="message-notice"
              onClick={() => {
                setRecipient(latestMessage.sender_person_id);
                setMode("messages");
              }}
            >
              <strong>
                Message au MD · {name(latestMessage.sender_person_id)}
              </strong>
              <span>{latestMessage.body}</span>
              <small>Lire et répondre</small>
            </button>
          )}
        </aside>
      )}
      <Dialog.Portal>
        <Dialog.Overlay className="dialog-overlay" />
        <Dialog.Content className="dialog-content private-dialog">
          <Dialog.Title>
            {mode === "agent"
              ? "Questions privées à l’agent"
              : "Messages privés avec le MD"}
          </Dialog.Title>
          <Dialog.Description>
            {mode === "agent"
              ? "Votre question et sa réponse sont conservées, visibles par vous et les MD. Les autres joueurs ne les voient pas."
              : "Chaque message est conservé. Seuls son expéditeur et son destinataire peuvent le lire."}
          </Dialog.Description>
          <Dialog.Close asChild>
            <button
              className="subtle private-close"
              aria-label="Fermer les échanges privés"
            >
              Fermer
            </button>
          </Dialog.Close>
          {mode === "agent" ? (
            <>
              <form
                onSubmit={async (event) => {
                  event.preventDefault();
                  setBusy(true);
                  setError("");
                  try {
                    await api(path, "POST", {
                      question: question.trim(),
                      model: deep ? "smart" : "fast",
                    });
                    setQuestion("");
                    await client.invalidateQueries({
                      queryKey: ["private-questions", session.id, personId],
                    });
                  } catch (failure) {
                    setError((failure as Error).message);
                  } finally {
                    setBusy(false);
                  }
                }}
              >
                <label htmlFor="private-question">
                  Question de règles ou de référence
                </label>
                <textarea
                  id="private-question"
                  value={question}
                  onChange={(event) => setQuestion(event.target.value)}
                  maxLength={2000}
                  required
                  placeholder="Comment fonctionne la concentration ?"
                />
                <label className="deep-toggle">
                  <input
                    type="checkbox"
                    checked={deep}
                    onChange={(event) => setDeep(event.target.checked)}
                  />{" "}
                  Réponse approfondie (Sonnet)
                </label>
                <button
                  disabled={
                    busy ||
                    !question.trim() ||
                    !session.knowledge_base_id ||
                    !["LIVE", "PAUSED", "ENDED"].includes(session.status)
                  }
                >
                  {busy ? "Envoi…" : "Demander en privé"}
                </button>
                {!session.knowledge_base_id && (
                  <p className="muted">
                    Le MD doit choisir une base de jeu dans les réglages de la
                    table.
                  </p>
                )}
                {["DRAFT", "READY"].includes(session.status) && (
                  <p className="muted">
                    Les questions seront disponibles après le démarrage de la
                    partie.
                  </p>
                )}
              </form>
              {(error || questions.error) && (
                <p role="alert">{error || questions.error?.message}</p>
              )}
              <div
                className="private-history"
                aria-label="Historique des questions privées"
              >
                {!questions.data?.items.length && (
                  <p className="muted">
                    Les questions et réponses apparaîtront ici.
                  </p>
                )}
                {questions.data?.items.map((item) => (
                  <article
                    className="private-record agent-record"
                    key={item.id}
                  >
                    <div className="private-record-meta">
                      <strong>Agent privé · {name(item.person_id)}</strong>
                      <time>
                        {new Date(item.created_at).toLocaleString("fr-FR")}
                      </time>
                    </div>
                    <p>{item.question}</p>
                    {item.result ? (
                      <>
                        <p className="private-answer">{item.result.answer}</p>
                        <small>
                          {item.result.method === "extractive"
                            ? "Extraits de référence · sans synthèse IA"
                            : item.result.method === "not_found"
                              ? "Information non trouvée dans la base"
                              : item.result.method === "llm_knowledge"
                                ? "Connaissances de l’IA (hors base, à vérifier)"
                                : "Réponse de l’agent, appuyée sur la base"}
                        </small>
                        {!!item.result.citations.length && (
                          <details>
                            <summary>Vérifier les sources</summary>
                            {item.result.citations.map((source) => (
                              <blockquote key={source.id}>
                                <a
                                  href={source.source_url}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                >
                                  {source.title}
                                </a>
                                <p>{source.excerpt}</p>
                              </blockquote>
                            ))}
                          </details>
                        )}
                      </>
                    ) : (
                      <p role="status">
                        {["error", "obsolete"].includes(item.status)
                          ? "Réponse indisponible. Vous pouvez poser à nouveau la question."
                          : "L’agent recherche une réponse…"}
                      </p>
                    )}
                  </article>
                ))}
              </div>
            </>
          ) : (
            <PrivateMessages
              key={recipient}
              session={session}
              personId={personId}
              initialRecipient={recipient}
            />
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
