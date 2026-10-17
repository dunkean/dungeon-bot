import { useState } from "react";
import { api, type Health } from "./api";

export function LocalHost({
  id,
  health,
  canManage,
  canSupplyCompute,
  status,
  refresh,
}: {
  id: string;
  health?: Health;
  canManage: boolean;
  canSupplyCompute: boolean;
  status: string;
  refresh: () => Promise<unknown>;
}) {
  const [pairing, setPairing] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const local = health?.compute_mode === "local_host";
  async function pair() {
    setBusy(true);
    setError("");
    try {
      const result = await api<{ pairing_url: string }>(
        `/sessions/${id}/local-host`,
        "POST",
      );
      setPairing(result.pairing_url);
      await refresh();
    } catch (error) {
      setError((error as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <section className="panel">
      <h2>
        {local
          ? "Fournisseur de calcul IA"
          : "Choisir un fournisseur de calcul"}
      </h2>
      <p>
        {local
          ? health?.connected
            ? health.ready
              ? "PC connecté · pile IA prête"
              : "PC connecté · pile IA à préparer"
            : "PC hôte déconnecté · capture indisponible"
          : "Le MJ peut piloter depuis un PC ou une tablette. Les modèles tournent sur le PC du fournisseur, qui peut aussi être MJ ou joueur."}
      </p>
      {health?.detail && local && <p role="status">{health.detail}</p>}
      {local && (
        <p className="muted">
          Le son passe par le site puis rejoint le PC hôte. Gardez DungeonBot
          Hôte ouvert pendant la partie.
        </p>
      )}
      <p className="muted">
        Le MJ garde les commandes de la partie. Le fournisseur prépare sa pile
        IA et connecte son PC avec un lien d’appairage. Le logiciel s’installe
        uniquement sur ce PC.
      </p>
      {canSupplyCompute && (
        <>
          <p>
            <a
              href="http://127.0.0.1:8095"
              target="_blank"
              rel="noopener noreferrer"
            >
              Ouvrir DungeonBot Hôte sur ce PC ↗
            </a>
          </p>
          <button
            disabled={busy || !["DRAFT", "READY", "PAUSED"].includes(status)}
            onClick={pair}
          >
            {local
              ? "Appairer ou remplacer le PC de calcul"
              : "Créer un lien d’appairage"}
          </button>
          {pairing && (
            <div>
              <label htmlFor="host-pairing">
                Lien temporaire à transmettre au fournisseur et à coller dans
                DungeonBot Hôte sur son PC (10 minutes, une utilisation)
              </label>
              <input
                id="host-pairing"
                type="password"
                value={pairing}
                readOnly
                autoComplete="off"
              />
              <button
                className="subtle"
                onClick={async () => {
                  try {
                    await navigator.clipboard.writeText(pairing);
                  } catch {
                    setError("Sélectionnez le lien et copiez-le manuellement.");
                  }
                }}
              >
                Copier le lien d’appairage
              </button>
              <button className="subtle" onClick={() => setPairing("")}>
                Masquer le lien
              </button>
            </div>
          )}
          {local && (
            <button
              className="danger"
              disabled={busy}
              onClick={async () => {
                setBusy(true);
                setError("");
                try {
                  await api(`/sessions/${id}/local-host`, "DELETE");
                  setPairing("");
                  await refresh();
                } catch (error) {
                  setError((error as Error).message);
                } finally {
                  setBusy(false);
                }
              }}
            >
              Révoquer l’accès de ce PC
            </button>
          )}
        </>
      )}
      {canManage && (
        <p className="muted">
          Vous pouvez autoriser un participant à fournir le calcul dans ses
          rôles, ou déléguer ce lien à un fournisseur extérieur sans compte
          joueur. Ce lien donne accès au calcul du lobby, sans commandes MJ.
        </p>
      )}
      {error && (
        <p className="alert" role="alert">
          {error}
        </p>
      )}
    </section>
  );
}
