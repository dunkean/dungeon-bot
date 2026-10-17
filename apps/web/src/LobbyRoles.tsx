import { useState } from "react";
import { api, type Participant } from "./api";

export function LobbyRoles({
  id,
  participant: p,
  own,
  canManage,
  refresh,
}: {
  id: string;
  participant: Participant;
  own: boolean;
  canManage: boolean;
  refresh: () => Promise<unknown>;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [optimistic, setOptimistic] = useState<
    Partial<Pick<Participant, "role" | "is_player" | "is_compute_provider">>
  >({});
  const labels = {
    gm: "MJ",
    compute_provider: "Fournisseur de calcul",
    player: "Joueur",
  };
  async function change(
    data: Partial<
      Pick<Participant, "role" | "is_player" | "is_compute_provider">
    >,
  ) {
    setBusy(true);
    setError("");
    setOptimistic(data);
    try {
      await api(
        `/sessions/${id}/participants/${p.participant_id}`,
        "PATCH",
        data,
      );
      await refresh();
    } catch (error) {
      setError((error as Error).message);
    } finally {
      setOptimistic({});
      setBusy(false);
    }
  }
  return (
    <div>
      <p className="muted">
        {p.roles.map((role) => labels[role]).join(" · ") || "Participant"}
      </p>
      {(canManage || own) && (
        <fieldset disabled={busy} className="lobby-role-controls">
          <legend>Rôles de {p.person.display_name}</legend>
          {canManage && (
            <label className="check">
              <input
                type="checkbox"
                aria-label={`MJ pour ${p.person.display_name}`}
                checked={
                  optimistic.role !== undefined
                    ? optimistic.role === "co_gm"
                    : p.roles.includes("gm")
                }
                disabled={p.gm_from_campaign}
                onChange={(event) =>
                  change({
                    role: event.target.checked
                      ? "co_gm"
                      : p.person.is_ephemeral
                        ? "guest"
                        : "player",
                  })
                }
              />
              MJ {p.gm_from_campaign && "(droits de campagne)"}
            </label>
          )}
          {canManage && (
            <label className="check">
              <input
                type="checkbox"
                aria-label={`Fournisseur de calcul pour ${p.person.display_name}`}
                checked={
                  optimistic.is_compute_provider ?? p.is_compute_provider
                }
                disabled={p.person.is_ephemeral}
                onChange={(event) =>
                  change({ is_compute_provider: event.target.checked })
                }
              />
              Fournisseur de calcul
            </label>
          )}
          <label className="check">
            <input
              type="checkbox"
              aria-label={`Joueur pour ${p.person.display_name}`}
              checked={optimistic.is_player ?? p.is_player}
              onChange={(event) => change({ is_player: event.target.checked })}
            />
            Joueur
          </label>
        </fieldset>
      )}
      {error && (
        <p className="alert" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}
