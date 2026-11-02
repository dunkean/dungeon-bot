import { useState } from "react";
import { api } from "./api";

type Answer = {
  answer: string;
  sources: string[];
  model: string | null;
  context_count: number;
  evidence: { id: string; text: string }[];
};
export function LocalAssistant({ id, ready }: { id: string; ready: boolean }) {
  const [question, setQuestion] = useState("");
  const [deep, setDeep] = useState(false);
  const [answer, setAnswer] = useState<Answer | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function ask(value: string) {
    setBusy(true);
    setAnswer(null);
    setError("");
    try {
      setAnswer(
        await api<Answer>(`/sessions/${id}/assistant`, "POST", {
          question: value,
          model: deep ? "smart" : "fast",
        }),
      );
    } catch (error) {
      setError((error as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <section className="panel">
      <h2>Assistant du MJ</h2>
      <p className="muted">
        Posez une question sur les derniers échanges finalisés. Les propositions
        restent à votre appréciation.
      </p>
      <div>
        <button
          className="subtle"
          disabled={busy || !ready}
          onClick={() =>
            ask(
              "Résume la situation actuelle, les décisions des joueurs et les questions ouvertes.",
            )
          }
        >
          Résumer la situation
        </button>
        <button
          className="subtle"
          disabled={busy || !ready}
          onClick={() =>
            ask(
              "Propose trois pistes pour la prochaine scène, en distinguant les faits connus de tes idées.",
            )
          }
        >
          Proposer la suite
        </button>
      </div>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (question.trim()) ask(question);
        }}
      >
        <label htmlFor="mj-question">Votre question</label>
        <textarea
          id="mj-question"
          maxLength={2000}
          value={question}
          onChange={(event) => setQuestion(event.target.value)}
          placeholder="Qu’avons-nous appris sur la porte oubliée ?"
        />
        <label className="deep-toggle">
          <input
            type="checkbox"
            checked={deep}
            onChange={(event) => setDeep(event.target.checked)}
          />{" "}
          Réponse approfondie (Sonnet)
        </label>
        <button disabled={busy || !ready || !question.trim()}>
          {busy ? "Réflexion…" : "Demander à l’assistant"}
        </button>
      </form>
      {answer && (
        <div role="status">
          <p style={{ whiteSpace: "pre-wrap" }}>{answer.answer}</p>
          <p className="muted">
            Contexte : {answer.context_count} répliques récentes ·{" "}
            {answer.sources.length} sources citées ·{" "}
            {answer.model || "sans inférence"}
          </p>
          {answer.evidence.length > 0 && (
            <details>
              <summary>Voir les répliques citées</summary>
              {answer.evidence.map((excerpt) => (
                <blockquote key={excerpt.id}>{excerpt.text}</blockquote>
              ))}
            </details>
          )}
        </div>
      )}
      {error && (
        <p role="alert" className="alert">
          {error}
        </p>
      )}
    </section>
  );
}
