import { lazy, Suspense, useState } from "react";
import * as Dialog from "@radix-ui/react-dialog";
import { useQueryClient } from "@tanstack/react-query";
import { api } from "./api";
import "./lobbyInvite.css";

const QRCodeSVG = lazy(() =>
  import("qrcode.react").then((module) => ({ default: module.QRCodeSVG })),
);

type Invitation = {
  id: string;
  url: string;
  expires_at: string;
  max_uses: number;
};

export function LobbyInvite({
  id,
  disabled,
}: {
  id: string;
  disabled: boolean;
}) {
  const client = useQueryClient();
  const [invite, setInvite] = useState<Invitation | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [copied, setCopied] = useState(false);

  async function create(form: HTMLFormElement) {
    const data = new FormData(form);
    setBusy(true);
    setError("");
    setCopied(false);
    try {
      setInvite(
        await api<Invitation>(`/sessions/${id}/invite`, "POST", {
          max_uses: Number(data.get("places")),
          expires_hours: Number(data.get("hours")),
        }),
      );
      await client.invalidateQueries({ queryKey: ["invitations", id] });
    } catch (error) {
      setError((error as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function copy() {
    if (!invite) return;
    try {
      await navigator.clipboard.writeText(invite.url);
      setCopied(true);
      setError("");
    } catch {
      setError("Sélectionnez le lien ci-dessus pour le copier manuellement.");
    }
  }

  async function share() {
    if (!invite) return;
    try {
      await navigator.share({
        title: "Rejoindre ma table DungeonBot",
        url: invite.url,
      });
    } catch (error) {
      if (!(error instanceof DOMException && error.name === "AbortError")) {
        setError("Le partage est indisponible. Utilisez « Copier le lien ».");
      }
    }
  }

  async function revoke() {
    if (!invite) return;
    setBusy(true);
    setError("");
    try {
      await api(`/sessions/${id}/invitations/${invite.id}`, "DELETE");
      setInvite(null);
      setCopied(false);
      await client.invalidateQueries({ queryKey: ["invitations", id] });
    } catch (error) {
      setError((error as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog.Root>
      <Dialog.Trigger asChild>
        <button className="subtle" disabled={disabled}>
          Inviter des joueurs
        </button>
      </Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Overlay className="dialog-overlay" />
        <Dialog.Content className="dialog-content lobby-invite">
          <div className="lobby-invite-heading">
            <Dialog.Title>Inviter à votre table</Dialog.Title>
            <Dialog.Close asChild>
              <button className="subtle" aria-label="Fermer l’invitation">
                ×
              </button>
            </Dialog.Close>
          </div>
          <Dialog.Description>
            Envoyez le lien court ou montrez le QR code. Chaque joueur choisit
            son pseudo et entre directement dans le lobby, sans compte ni
            validation du MD.
          </Dialog.Description>
          {invite ? (
            <div className="lobby-invite-result">
              <div className="lobby-invite-qr">
                <Suspense fallback={<span>Préparation du QR code…</span>}>
                  <QRCodeSVG
                    value={invite.url}
                    size={240}
                    marginSize={4}
                    title="Scanner pour rejoindre le lobby"
                  />
                </Suspense>
              </div>
              <label>
                Lien court du lobby
                <input
                  readOnly
                  value={invite.url}
                  onFocus={(event) => event.target.select()}
                />
              </label>
              <div className="lobby-invite-actions">
                <button onClick={copy}>
                  {copied ? "Lien copié" : "Copier le lien"}
                </button>
                {typeof navigator.share === "function" && (
                  <button className="subtle" onClick={share}>
                    Partager le lien
                  </button>
                )}
              </div>
              <p className="muted" role="status">
                Jusqu’à {invite.max_uses} inscriptions · expire le{" "}
                {new Date(invite.expires_at).toLocaleString("fr-FR")}
              </p>
              <p>
                Le micro et la voix se configurent à l’arrivée. L’empreinte
                vocale reste facultative.
              </p>
              <button className="subtle" disabled={busy} onClick={revoke}>
                Désactiver ce lien
              </button>
            </div>
          ) : (
            <form
              onSubmit={(event) => {
                event.preventDefault();
                void create(event.currentTarget);
              }}
            >
              <div className="lobby-invite-options">
                <label>
                  Nombre de joueurs
                  <input
                    name="places"
                    type="number"
                    min={1}
                    max={50}
                    defaultValue={12}
                    required
                  />
                </label>
                <label>
                  Validité du lien
                  <select name="hours" defaultValue="24">
                    <option value="1">1 heure</option>
                    <option value="24">24 heures</option>
                    <option value="72">3 jours</option>
                    <option value="168">7 jours</option>
                  </select>
                </label>
              </div>
              <button disabled={busy}>
                {busy ? "Création du lien…" : "Générer le lien d’invitation"}
              </button>
            </form>
          )}
          {error && <p role="alert">{error}</p>}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
