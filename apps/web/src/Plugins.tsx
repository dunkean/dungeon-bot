import type { ComponentType } from "react";
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type Session } from "./api";

export type PluginContext = {
  session: Session;
  personId: string;
  privacyEpoch: number;
};
export type UIPlugin = {
  id: string;
  area?: WorkspaceArea;
  panels: Partial<Record<"lobby" | "timeline", ComponentType<PluginContext>>>;
};
export type WorkspaceArea =
  | "play"
  | "assistant"
  | "story"
  | "combat"
  | "messages"
  | "characters"
  | "settings";
type Manifest = {
  id: string;
  name: string;
  description: string;
  version: string;
  enabled: boolean;
  requires: string[];
  capabilities: string[];
  knowledge_roots?: string[];
};
type State = { api_version: number; version: number; items: Manifest[] };
const modules = import.meta.glob<UIPlugin>("./plugins/*.tsx", {
  eager: true,
  import: "default",
});
const extensions = Object.values(modules);
if (new Set(extensions.map((p) => p.id)).size !== extensions.length)
  throw new Error("Identifiant de plugin UI dupliqué");

export function usePlugins(id: string) {
  return useQuery({
    queryKey: ["plugins", id],
    queryFn: () => api<State>(`/sessions/${id}/plugins`),
    refetchInterval: 2000,
  });
}

export function PluginSlot({
  slot,
  area,
  ...context
}: PluginContext & { slot: "lobby" | "timeline"; area?: WorkspaceArea }) {
  const query = usePlugins(context.session.id);
  if (query.error)
    return (
      <p role="alert">
        Les extensions du lobby sont indisponibles : {query.error.message}
      </p>
    );
  return (
    <>
      {query.data?.items
        .filter((p) => p.enabled)
        .map((manifest) => {
          const extension = extensions.find((p) => p.id === manifest.id);
          const Panel =
            !area || (extension?.area || "settings") === area
              ? extension?.panels[slot]
              : undefined;
          return Panel ? (
            <Panel
              key={`${manifest.id}:${context.session.id}:${context.personId}:${context.privacyEpoch}`}
              {...context}
            />
          ) : null;
        })}
    </>
  );
}

export function PluginSettings({ session }: { session: Session }) {
  const query = usePlugins(session.id);
  const client = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  return (
    <section className="panel" aria-label="Plugins de la partie">
      <h2>Plugins du lobby</h2>
      <p className="muted">
        Choisissez les fonctions de cette partie. Les données sont conservées
        lors d’une désactivation.
      </p>
      {(error || query.error) && (
        <p role="alert" className="alert">
          {error || query.error?.message}
        </p>
      )}
      {query.data?.items.map((p) => (
        <div className="plugin-setting" key={p.id}>
          <label className="check">
            <input
              type="checkbox"
              checked={p.enabled}
              disabled={busy || !session.can_manage}
              onChange={async (e) => {
                const enabled = e.target.checked;
                setBusy(true);
                setError("");
                try {
                  await api(`/sessions/${session.id}/plugins`, "PATCH", {
                    expected_version: query.data!.version,
                    enabled: { [p.id]: enabled },
                  });
                  await Promise.all([
                    client.invalidateQueries({
                      queryKey: ["plugins", session.id],
                    }),
                    client.invalidateQueries({
                      queryKey: ["session", session.id],
                    }),
                  ]);
                } catch (e) {
                  setError((e as Error).message);
                } finally {
                  setBusy(false);
                }
              }}
            />{" "}
            {p.name} <small className="muted">v{p.version}</small>
          </label>
          <p className="muted">
            {p.description}
            {p.requires.length
              ? ` · Requiert : ${p.requires.map((id) => query.data?.items.find((plugin) => plugin.id === id)?.name || id).join(", ")}`
              : ""}
          </p>
        </div>
      ))}
    </section>
  );
}
