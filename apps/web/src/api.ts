export class APIError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}
export async function api<T>(
  path: string,
  method = "GET",
  data?: unknown,
): Promise<T> {
  const csrf = document.cookie
    .split("; ")
    .find((c) => c.startsWith("db_csrf="))
    ?.slice(8);
  const binary = data instanceof ArrayBuffer;
  const response = await fetch("/api/v1" + path, {
    method,
    credentials: "same-origin",
    headers: {
      ...(data
        ? {
            "Content-Type": binary
              ? "application/octet-stream"
              : "application/json",
          }
        : {}),
      ...(csrf ? { "X-CSRF-Token": decodeURIComponent(csrf) } : {}),
    },
    body: data ? (binary ? data : JSON.stringify(data)) : undefined,
  });
  if (!response.ok) {
    let detail = "Une erreur est survenue";
    try {
      const body = await response.json();
      detail =
        typeof body.detail === "string" ? body.detail : "Données invalides";
    } catch {}
    throw new APIError(response.status, detail);
  }
  const result =
    response.status === 204 ? (undefined as T) : await response.json();
  if (
    (method === "POST" &&
      path === "/consents" &&
      typeof data === "object" &&
      data !== null &&
      "granted" in data &&
      data.granted === false) ||
    (method === "DELETE" &&
      (path.startsWith("/voice-profiles/") ||
        path.endsWith("/retained-audio") ||
        /^\/(sessions|campaigns)\/[^/]+$/.test(path)))
  ) {
    window.dispatchEvent(new Event("dungeonbot-privacy-changed"));
    try {
      localStorage.setItem("dungeonbot.privacy-epoch", crypto.randomUUID());
    } catch {}
  }
  if (
    (method === "DELETE" && path === "/me") ||
    (method === "POST" &&
      [
        "/auth/register",
        "/auth/login",
        "/auth/logout",
        "/invitations/redeem",
      ].includes(path))
  ) {
    window.dispatchEvent(new Event("dungeonbot-auth-changed"));
    try {
      localStorage.setItem("dungeonbot.auth-epoch", crypto.randomUUID());
    } catch {}
  }
  return result;
}
export type Person = {
  id: string;
  display_name: string;
  is_ephemeral: boolean;
};
export type Me = {
  user_id: string | null;
  email: string | null;
  is_admin: boolean;
  person: Person;
};
export type Campaign = {
  id: string;
  name: string;
  role: string;
  settings: { players_can_export: boolean };
};
export type Participant = {
  participant_id: string;
  person: Person;
  role: string;
  roles: ("gm" | "compute_provider" | "player")[];
  gm_from_campaign: boolean;
  is_player: boolean;
  is_compute_provider: boolean;
  character_id: string | null;
  character_name: string | null;
  voice_enrolled: boolean;
  capture_consent: boolean;
};
export type Device = {
  id: string;
  name: string;
  status: string;
  owner_participant_id: string;
  participant_ids: string[];
};
export type Session = {
  id: string;
  campaign_id: string;
  knowledge_base_id: string | null;
  knowledge_revision: string | null;
  title: string;
  status: string;
  last_seq: number;
  version: number;
  settings: {
    retain_audio: boolean;
    remote_llm_opt_in: boolean;
    auto_rules_questions?: boolean;
    audio_retention_days: number;
    transcript_retention_days: number | null;
  };
  participants: Participant[];
  devices: Device[];
  characters: { id: string; name: string }[];
  own_participant_id: string | null;
  can_manage: boolean;
  can_supply_compute: boolean;
  started_at: string | null;
};
export type {
  UtteranceProjection as Utterance,
  LedgerEvent as Event,
} from "../../../packages/contracts/generated";
export type Health = {
  compute_mode?: "local_host";
  connected?: boolean;
  ready: boolean;
  mode: string;
  models?: Record<string, string>;
  detail?: string;
  remote_llm?: { enabled: boolean; provider: string | null };
  metrics?: Record<string, number>;
  classification?: {
    provider: string;
    configured_model: string;
    available: boolean;
    failure: string | null;
    accepted: number;
    fallbacks: number;
    services?: Record<string, { available: boolean; failure?: string }>;
  };
};
