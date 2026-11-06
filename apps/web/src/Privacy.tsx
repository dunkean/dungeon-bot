import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, type Me } from "./api";

type Action = (fn: () => Promise<unknown>) => Promise<void>;
type Preview = {
  owned_campaigns: { id: string; name: string }[];
  affected_utterances: number;
  affected_microphones: number;
  mixed_material_policy: string;
  worker_purge: string;
  backups: string;
};

export function PersonalData({
  me,
  action,
  onDeleted,
}: {
  me: Me;
  action: Action;
  onDeleted: () => void;
}) {
  const preview = useQuery({
    queryKey: ["personal-deletion"],
    queryFn: () => api<Preview>("/me/deletion-preview"),
  });
  const [confirmation, setConfirmation] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  return (
    <section className="panel">
      <h2>Mes données personnelles</h2>
      <p>
        Votre export contient votre identité, vos consentements, vos profils
        vocaux et les répliques qui vous sont attribuées. Les voix mélangées des
        autres participants ne sont pas jointes.
      </p>
      <a href="/api/v1/me/export" download>
        Télécharger mes données
      </a>
      <h3>Effacer mon identité{me.user_id ? " et mon compte" : " invitée"}</h3>
      {preview.error && <p role="alert">{preview.error.message}</p>}
      {preview.data && (
        <>
          <p>
            {preview.data.affected_utterances} répliques et{" "}
            {preview.data.affected_microphones} microphones concernés.
          </p>
          <p>{preview.data.mixed_material_policy}</p>
          <p>{preview.data.worker_purge}</p>
          <p>{preview.data.backups}</p>
          {preview.data.owned_campaigns.length > 0 && (
            <p role="status">
              Transférez ou supprimez d'abord vos campagnes :{" "}
              {preview.data.owned_campaigns.map((campaign) => (
                <a key={campaign.id} href={`/campaigns/${campaign.id}`}>
                  {campaign.name}{" "}
                </a>
              ))}
            </p>
          )}
          <form
            onSubmit={(event) => {
              event.preventDefault();
              setBusy(true);
              action(async () => {
                await api("/me", "DELETE", { confirmation, password });
                onDeleted();
              }).finally(() => setBusy(false));
            }}
          >
            {me.user_id && (
              <label>
                Mot de passe actuel
                <input
                  type="password"
                  value={password}
                  autoComplete="current-password"
                  required
                  maxLength={128}
                  onChange={(event) => setPassword(event.target.value)}
                />
              </label>
            )}
            <label>
              Pour confirmer l'effacement définitif, tapez SUPPRIMER
              <input
                value={confirmation}
                autoComplete="off"
                onChange={(event) => setConfirmation(event.target.value)}
              />
            </label>
            <button
              className="danger"
              disabled={
                busy ||
                confirmation !== "SUPPRIMER" ||
                preview.data.owned_campaigns.length > 0
              }
            >
              Effacer définitivement mes données
            </button>
          </form>
        </>
      )}
    </section>
  );
}

export function OwnershipActions({
  id,
  name,
  action,
  onDeleted,
}: {
  id: string;
  name: string;
  action: Action;
  onDeleted: () => void;
}) {
  const members = useQuery({
    queryKey: ["members", id],
    queryFn: () =>
      api<{ id: string; user_id: string; email: string; role: string }[]>(
        `/campaigns/${id}/members`,
      ),
  });
  const [target, setTarget] = useState("");
  const [approved, setApproved] = useState(false);
  const [deleteName, setDeleteName] = useState("");
  return (
    <section className="panel">
      <h2>Propriété et suppression</h2>
      <p>
        Le transfert conserve la campagne et ses transcriptions. Vous devenez
        co-MJ ; le nouveau propriétaire pourra retirer vos droits.
      </p>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          action(() =>
            api(`/campaigns/${id}/transfer`, "POST", {
              new_owner_user_id: target,
            }),
          );
        }}
      >
        <label>
          Nouveau propriétaire
          <select
            value={target}
            required
            onChange={(event) => {
              setTarget(event.target.value);
              setApproved(false);
            }}
          >
            <option value="">Choisir un membre inscrit</option>
            {members.data
              ?.filter((member) => member.role !== "owner")
              .map((member) => (
                <option key={member.id} value={member.user_id}>
                  {member.email}
                </option>
              ))}
          </select>
        </label>
        <label className="check">
          <input
            type="checkbox"
            checked={approved}
            onChange={(event) => setApproved(event.target.checked)}
          />
          Je transfère la propriété à ce membre.
        </label>
        <button disabled={!target || !approved}>Transférer la campagne</button>
      </form>
      <p>
        La suppression efface toutes les parties, transcriptions et données
        vocales invitées de cette campagne. Arrêtez ses captures avant de
        continuer.
      </p>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          action(async () => {
            await api(`/campaigns/${id}`, "DELETE");
            onDeleted();
          });
        }}
      >
        <label>
          Pour supprimer la campagne, retapez son nom
          <input
            value={deleteName}
            onChange={(event) => setDeleteName(event.target.value)}
          />
        </label>
        <button className="danger" disabled={deleteName !== name}>
          Supprimer définitivement la campagne
        </button>
      </form>
    </section>
  );
}
