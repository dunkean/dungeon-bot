import { useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type Session } from "./api";

type Message = {
  id: string;
  sender_person_id: string;
  recipient_person_id: string;
  body: string;
  created_at: string;
  read_at: string | null;
};
export function PrivateMessages({
  session,
  personId,
  initialRecipient = "",
}: {
  session: Session;
  personId: string;
  initialRecipient?: string;
}) {
  const client = useQueryClient();
  const recipients = session.participants.filter(
    (p) =>
      p.person.id !== personId &&
      (session.can_manage
        ? p.is_player || p.roles.includes("gm")
        : p.roles.includes("gm")),
  );
  const [recipient, setRecipient] = useState(
    initialRecipient ||
      (!session.can_manage ? recipients[0]?.person.id || "" : ""),
  );
  const [body, setBody] = useState("");
  const [before, setBefore] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const pending = useRef<{
    client_id: string;
    recipient_person_id: string;
    body: string;
  } | null>(null);
  const query = useQuery({
    queryKey: ["private-messages", session.id, personId, before],
    queryFn: () =>
      api<{ items: Message[]; unread: number; next_before: string | null }>(
        `/sessions/${session.id}/private-messages${before ? `?before=${before}` : ""}`,
      ),
    refetchInterval: 2000,
  });
  const name = (id: string) =>
    session.participants.find((p) => p.person.id === id)?.person.display_name ||
    "Participant";
  async function refresh() {
    await client.invalidateQueries({
      queryKey: ["private-messages", session.id, personId],
    });
  }
  return (
    <section className="panel private-messages" aria-label="Messages privés">
      <h2>{session.can_manage ? "Messages privés" : "Écrire au MD"}</h2>
      <p className="muted">
        Seuls l’expéditeur et le destinataire peuvent lire chaque message.
      </p>
      <form
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          setError("");
          try {
            const text = body.trim();
            if (
              !pending.current ||
              pending.current.body !== text ||
              pending.current.recipient_person_id !== recipient
            ) {
              pending.current = {
                client_id: crypto.randomUUID(),
                body: text,
                recipient_person_id: recipient,
              };
            }
            await api(
              `/sessions/${session.id}/private-messages`,
              "POST",
              pending.current,
            );
            pending.current = null;
            setBody("");
            setBefore(null);
            await refresh();
          } catch (e) {
            setError((e as Error).message);
          } finally {
            setBusy(false);
          }
        }}
      >
        <label htmlFor="private-recipient">
          {session.can_manage ? "Destinataire" : "MD destinataire"}
        </label>
        <select
          id="private-recipient"
          value={recipient}
          onChange={(e) => setRecipient(e.target.value)}
          required
        >
          <option value="">
            {session.can_manage ? "Choisir un destinataire" : "Choisir un MD"}
          </option>
          {recipients.map((p) => (
            <option key={p.person.id} value={p.person.id}>
              {p.person.display_name}
            </option>
          ))}
        </select>
        <label htmlFor="private-body">Message confidentiel</label>
        <textarea
          id="private-body"
          value={body}
          maxLength={4000}
          required
          onChange={(e) => setBody(e.target.value)}
          placeholder={
            session.can_manage
              ? "Tu reconnais le symbole gravé sur la porte…"
              : "Je voudrais tenter une action discrète…"
          }
        />
        <button disabled={busy || !recipient || !body.trim()}>
          Envoyer en privé
        </button>
      </form>
      {(error || query.error) && (
        <p role="alert" className="alert">
          {error || query.error?.message}
        </p>
      )}
      {!query.error && (
        <>
          <p role="status">{query.data?.unread ?? 0} message(s) non lu(s)</p>
          {!query.data?.items.length && (
            <p className="muted">Vos messages privés apparaîtront ici.</p>
          )}
          {query.data?.items.map((m) => (
            <article className="knowledge-card" key={m.id}>
              <p className="muted">
                {name(m.sender_person_id)} → {name(m.recipient_person_id)} ·{" "}
                {new Date(m.created_at).toLocaleString()}
              </p>
              <p className="knowledge-answer">{m.body}</p>
              {m.recipient_person_id === personId && !m.read_at ? (
                <button
                  className="subtle"
                  disabled={busy}
                  onClick={async () => {
                    setBusy(true);
                    setError("");
                    try {
                      await api(
                        `/sessions/${session.id}/private-messages/${m.id}/read`,
                        "POST",
                      );
                      await refresh();
                    } catch (e) {
                      setError((e as Error).message);
                    } finally {
                      setBusy(false);
                    }
                  }}
                >
                  Marquer comme lu
                </button>
              ) : (
                <small className="muted">{m.read_at ? "Lu" : "Envoyé"}</small>
              )}
            </article>
          ))}
          {query.data?.next_before && (
            <button
              className="subtle"
              onClick={() => setBefore(query.data!.next_before)}
            >
              Messages précédents
            </button>
          )}
          {before && (
            <button className="subtle" onClick={() => setBefore(null)}>
              Revenir aux derniers messages
            </button>
          )}
        </>
      )}
    </section>
  );
}
