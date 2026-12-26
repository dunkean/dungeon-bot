// Prepared table (lobby owner): players, characters and the GM seat, plus the single table link / QR
// code. Each phone opens it, picks a seat, consents, records its voiceprint and can add more players
// sitting by the same phone. Unknown people are blocked (only these seats can join).
import { lazy, Suspense, useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type Session } from "./api";

const QRCodeSVG = lazy(() =>
  import("qrcode.react").then((module) => ({ default: module.QRCodeSVG })),
);

export type Seat = {
  id: string;
  player: string;
  character: string | null;
  role: "player" | "gm";
  participant_id: string | null;
  person_id: string | null;
  claimed: boolean;
  claimed_at: string | null;
  voice_enrolled?: boolean;
  phone_holder?: string | null;
};
type Draft = {
  id?: string;
  player: string;
  character: string;
  role: "player" | "gm";
};

export function useSeats(sessionId: string, enabled = true) {
  return useQuery({
    queryKey: ["seats", sessionId],
    queryFn: () =>
      api<{ seats: Seat[]; link: boolean }>(`/sessions/${sessionId}/seats`),
    enabled,
    refetchInterval: 4000,
  });
}

export function TableSeatsPanel({ session }: { session: Session }) {
  const client = useQueryClient();
  const seats = useSeats(session.id);
  const [drafts, setDrafts] = useState<Draft[] | null>(null);
  const [link, setLink] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [big, setBig] = useState(false);
  const ended = session.status === "STOPPING"; // a stopped lobby stays open: its table can be edited
  const rows: Draft[] =
    drafts ??
    (seats.data?.seats || []).map((seat) => ({
      id: seat.id,
      player: seat.player,
      character: seat.character || "",
      role: seat.role,
    }));
  const byId = new Map(
    (seats.data?.seats || []).map((seat) => [seat.id, seat]),
  );

  useEffect(() => {
    if (!seats.data?.link || link || ended) return;
    api<{ url: string }>(`/sessions/${session.id}/seat-link`, "POST")
      .then((reply) => setLink(reply.url))
      .catch(() => {});
  }, [seats.data?.link, link, session.id, ended]);

  async function run(fn: () => Promise<void>) {
    setBusy(true);
    setError("");
    try {
      await fn();
      await client.invalidateQueries({ queryKey: ["seats", session.id] });
      await client.invalidateQueries({ queryKey: ["session", session.id] });
    } catch (failure) {
      setError((failure as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const save = () =>
    run(async () => {
      const clean = rows.filter((row) => row.player.trim());
      await api(`/sessions/${session.id}/seats`, "PUT", {
        seats: clean.map((row) => ({
          id: row.id || null,
          player: row.player.trim(),
          character: row.character.trim() || null,
          role: row.role,
        })),
      });
      setDrafts(null);
      if (!link && clean.length) {
        const reply = await api<{ url: string }>(
          `/sessions/${session.id}/seat-link`,
          "POST",
        );
        setLink(reply.url);
      }
    });
  const edit = (index: number, patch: Partial<Draft>) =>
    setDrafts(rows.map((row, i) => (i === index ? { ...row, ...patch } : row)));
  const ready = (seats.data?.seats || []).filter(
    (seat) => seat.voice_enrolled,
  ).length;
  const total = seats.data?.seats.length || 0;

  return (
    <section className="panel table-seats" aria-label="Joueurs de la table">
      <h2>Joueurs de la table</h2>
      <p className="muted">
        Entrez les joueurs, leur personnage et le maître de jeu. Les téléphones
        scannent le QR code, choisissent leur place puis enregistrent leur
        empreinte vocale. Personne d’autre ne peut entrer. Un téléphone peut
        servir à plusieurs joueurs.
      </p>
      {rows.map((row, index) => {
        const seat = row.id ? byId.get(row.id) : undefined;
        return (
          <div className="seat-row" key={row.id || `new-${index}`}>
            <input
              aria-label="Joueur"
              placeholder="Joueur"
              value={row.player}
              maxLength={100}
              disabled={ended}
              onChange={(e) => edit(index, { player: e.target.value })}
            />
            <input
              aria-label="Personnage"
              placeholder={row.role === "gm" ? "—" : "Personnage"}
              value={row.character}
              maxLength={100}
              disabled={ended || row.role === "gm"}
              onChange={(e) => edit(index, { character: e.target.value })}
            />
            <select
              aria-label="Rôle"
              value={row.role}
              disabled={ended}
              onChange={(e) =>
                edit(index, {
                  role: e.target.value as Draft["role"],
                  character: e.target.value === "gm" ? "" : row.character,
                })
              }
            >
              <option value="player">Joueur</option>
              <option value="gm">Maître de jeu</option>
            </select>
            <span className="seat-state">
              {!seat
                ? "à enregistrer"
                : !seat.claimed
                  ? "en attente"
                  : seat.voice_enrolled
                    ? "✓ prêt (voix)"
                    : "connecté · empreinte à faire"}
            </span>
            {seat?.claimed ? (
              <button
                className="subtle"
                disabled={busy || drafts !== null}
                title="Libère la place (mauvais joueur, téléphone perdu)"
                onClick={() =>
                  confirm(`Libérer la place de ${seat.player} ?`) &&
                  run(async () => {
                    await api(
                      `/sessions/${session.id}/seats/${seat.id}/release`,
                      "POST",
                    );
                  })
                }
              >
                Libérer
              </button>
            ) : (
              <button
                className="subtle"
                disabled={ended}
                aria-label="Retirer cette ligne"
                onClick={() => setDrafts(rows.filter((_, i) => i !== index))}
              >
                ×
              </button>
            )}
          </div>
        );
      })}
      {!ended && (
        <div className="lobby-invite-actions">
          <button
            className="subtle"
            onClick={() =>
              setDrafts([
                ...rows,
                { player: "", character: "", role: "player" },
              ])
            }
          >
            + Ajouter un joueur
          </button>
          {!rows.some((row) => row.role === "gm") && (
            <button
              className="subtle"
              onClick={() =>
                setDrafts([...rows, { player: "", character: "", role: "gm" }])
              }
            >
              + Maître de jeu
            </button>
          )}
          <button disabled={busy || drafts === null} onClick={save}>
            Enregistrer la table
          </button>
          {!link && (
            <button
              className="subtle"
              disabled={busy}
              onClick={() =>
                run(async () => {
                  const reply = await api<{ url: string }>(
                    `/sessions/${session.id}/seat-link`,
                    "POST",
                  );
                  setLink(reply.url);
                })
              }
            >
              Créer le lien de la table
            </button>
          )}
          {drafts !== null && (
            <button className="subtle" onClick={() => setDrafts(null)}>
              Annuler
            </button>
          )}
        </div>
      )}
      {error && <p className="alert">{error}</p>}
      {total > 0 && (
        <p role="status">
          {ready}/{total} joueurs prêts (empreinte vocale faite).
        </p>
      )}
      {link && !ended && (
        <div className={"seat-link" + (big ? " big" : "")}>
          <Suspense fallback={<p>QR code…</p>}>
            <QRCodeSVG value={link} size={big ? 360 : 180} includeMargin />
          </Suspense>
          <div>
            <p>
              <strong>Lien de la table</strong> (à scanner avec chaque
              téléphone)
            </p>
            <code className="seat-url">{link}</code>
            <div className="lobby-invite-actions">
              <button className="subtle" onClick={() => setBig(!big)}>
                {big ? "Réduire le QR code" : "Agrandir le QR code"}
              </button>
              <button
                className="subtle"
                onClick={() => navigator.clipboard?.writeText(link)}
              >
                Copier
              </button>
              <button
                className="subtle"
                onClick={() =>
                  confirm(
                    "Remplacer le lien ? L’ancien QR code ne marchera plus.",
                  ) &&
                  run(async () => {
                    const reply = await api<{ url: string }>(
                      `/sessions/${session.id}/seat-link?renew=true`,
                      "POST",
                    );
                    setLink(reply.url);
                  })
                }
              >
                Nouveau lien
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
