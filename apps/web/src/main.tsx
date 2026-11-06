import React, { lazy, Suspense, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import * as Dialog from "@radix-ui/react-dialog";
import {
  api,
  APIError,
  type Campaign,
  type Health,
  type Me,
  type Session,
  type Utterance,
} from "./api";
import { Microphone, type CaptureState } from "./audio";
import { useTimeline } from "./useTimeline";
import { matchesFilters } from "./timeline";
import { PersonalData, OwnershipActions } from "./Privacy";
import { pcmWav } from "./pcm";
import { AudioPlayback } from "./AudioPlayback";
import { SessionData } from "./SessionData";
import { LocalHost } from "./LocalHost";
import { LobbyInvite } from "./LobbyInvite";
import { PrivateChannel } from "./PrivateChannel";
import { LobbyRoles } from "./LobbyRoles";
import { LocalAssistant } from "./LocalAssistant";
import { KnowledgeSelect } from "./Knowledge";
import { TableConsole } from "./TableConsole";
import { GameContextPanel } from "./GameContext";
import { CalibrationBanner, RecordingNotice } from "./Calibration";
import { VoiceQuestion } from "./VoiceQuestion";
import { STOP_CONFIRM, TableJoin, tableLinkKey } from "./TableJoin";
import { TableSeatsPanel, useSeats, type Seat } from "./TableSeats";
import { LobbyChat } from "./LobbyChat";
import { UtteranceDetails } from "./UtteranceDetails";
import {
  captureConstraints,
  getCaptureConstraints,
  isDiscarded,
  useClientTuning,
} from "./tableTypes";
import {
  PluginSettings,
  PluginSlot,
  usePlugins,
  type WorkspaceArea,
} from "./Plugins";
import { HelpLauncher } from "./Copilot";
import {
  Icon,
  RpgShell,
  SessionTabs,
  TableOverview,
  ParticipantsPreview,
} from "./RpgUI";
import "./style.css";
import "./rpg.css";
import "./copilot.css";
import "./chronicle.css";
import "./privateChannel.css";
import "./tableConsole.css";

const QRCodeSVG = lazy(() =>
  import("qrcode.react").then((module) => ({ default: module.QRCodeSVG })),
);
const VirtualChronicle = lazy(() => import("./VirtualChronicle"));

const queryClient = new QueryClient({
  defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
});
const labels: Record<string, string> = {
  IN_CHARACTER: "En jeu",
  OUT_OF_CHARACTER: "Hors jeu",
  GM_NARRATION: "Narration MJ",
  RULES_MECHANICS: "Règles",
  UNKNOWN: "Indéterminé",
};
const statusLabels: Record<string, string> = {
  DRAFT: "Brouillon",
  READY: "Prête",
  LIVE: "En cours",
  PAUSED: "En pause",
  STOPPING: "Arrêt en cours",
  ENDED: "Arrêtée",
};
function useRoute() {
  const [path, setPath] = useState(location.pathname);
  useEffect(() => {
    const fn = () => setPath(location.pathname);
    addEventListener("popstate", fn);
    return () => removeEventListener("popstate", fn);
  }, []);
  return path;
}
function navigate(path: string) {
  history.pushState({}, "", path);
  dispatchEvent(new PopStateEvent("popstate"));
}
function Link({ to, children }: { to: string; children: React.ReactNode }) {
  return (
    <a
      href={to}
      onClick={(e) => {
        if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || e.button !== 0)
          return;
        e.preventDefault();
        navigate(to);
      }}
    >
      {children}
    </a>
  );
}
function App() {
  const path = useRoute();
  const client = useQueryClient();
  const [error, setError] = useState("");
  const [privacyScope, setPrivacyScope] = useState(0);
  useEffect(() => {
    const reset = () => {
      client.cancelQueries();
      client.removeQueries({
        predicate: (query) => query.queryKey[0] !== "me",
      });
      client.resetQueries({ queryKey: ["me"] });
    };
    window.addEventListener("dungeonbot-auth-changed", reset);
    const privacyReset = () => {
      client.cancelQueries();
      client.removeQueries({
        predicate: (query) => query.queryKey[0] !== "me",
      });
      setPrivacyScope((epoch) => epoch + 1);
    };
    window.addEventListener("dungeonbot-privacy-changed", privacyReset);
    const otherTab = (event: StorageEvent) => {
      if (event.key === "dungeonbot.auth-epoch") reset();
      if (event.key === "dungeonbot.privacy-epoch") privacyReset();
    };
    window.addEventListener("storage", otherTab);
    return () => {
      window.removeEventListener("dungeonbot-auth-changed", reset);
      window.removeEventListener("dungeonbot-privacy-changed", privacyReset);
      window.removeEventListener("storage", otherTab);
    };
  }, [client]);
  const me = useQuery({ queryKey: ["me"], queryFn: () => api<Me>("/me") });
  async function action(fn: () => Promise<unknown>) {
    setError("");
    try {
      await fn();
      await client.invalidateQueries();
    } catch (e) {
      setError((e as Error).message);
    }
  }
  const sessionId = path.startsWith("/sessions/") ? path.split("/")[2] : null;
  useEffect(() => {
    // A guest signed out by time: the stored table link brings the persona back, with nothing to enter.
    if (!(me.error instanceof APIError) || me.error.status !== 401) return;
    const token = sessionId && localStorage.getItem(tableLinkKey(sessionId));
    if (token) location.href = "/t#" + token;
  }, [me.error, sessionId]);
  return (
    <RpgShell
      me={me.data}
      path={path}
      navigate={navigate}
      logout={() =>
        action(async () => {
          await api("/auth/logout", "POST");
          navigate("/");
        })
      }
    >
      {error && (
        <div className="alert" role="alert">
          {error}
          <button aria-label="Fermer le message" onClick={() => setError("")}>
            ×
          </button>
        </div>
      )}
      {path === "/join" || path === "/j" ? (
        <GuestJoin action={action} />
      ) : path === "/t" ? (
        <TableJoin navigate={navigate} />
      ) : path === "/a" ? (
        <AdminLink navigate={navigate} />
      ) : me.isPending ? (
        <p>Ouverture du grimoire…</p>
      ) : !me.data ? (
        <Auth action={action} />
      ) : path === "/profile" ? (
        <Profile
          key={`${me.data.person.id}:${privacyScope}`}
          me={me.data}
          action={action}
        />
      ) : path === "/admin" ? (
        <Admin />
      ) : sessionId ? (
        <SessionPage
          key={`${sessionId}:${me.data.person.id}:${privacyScope}`}
          id={sessionId}
          me={me.data}
          action={action}
        />
      ) : path.startsWith("/campaigns/") ? (
        <CampaignPage id={path.split("/")[2]} action={action} />
      ) : (
        <Dashboard me={me.data} action={action} />
      )}
    </RpgShell>
  );
}
type Action = (fn: () => Promise<unknown>) => Promise<void>;
function Auth({ action }: { action: Action }) {
  const [register, setRegister] = useState(false);
  return (
    <div className="auth-layout">
      <section>
        <p className="eyebrow">LES DÉS TOMBENT. L’HISTOIRE RESTE.</p>
        <h1>
          Vivez la partie.
          <br />
          <em>Gardez chaque réplique.</em>
        </h1>
        <p className="intro">
          Des voix autour d’une table, une mémoire commune. DungeonBot relie les
          microphones de votre groupe et conserve un récit que votre MJ peut
          corriger.
        </p>
        <div className="feature-line">
          ● Transcription live <span>✦</span> Personnes & personnages{" "}
          <span>✦</span> Historique révisé
        </div>
      </section>
      <section className="panel">
        <h2>{register ? "Entrez dans l’aventure" : "Retrouvez votre table"}</h2>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            const f = new FormData(e.currentTarget);
            action(async () => {
              await api("/auth/" + (register ? "register" : "login"), "POST", {
                email: f.get("email"),
                password: f.get("password"),
                ...(register ? { display_name: f.get("name") } : {}),
              });
            });
          }}
        >
          {register && (
            <label>
              Votre pseudo
              <input name="name" required maxLength={100} />
            </label>
          )}
          <label>
            E-mail
            <input name="email" type="email" autoComplete="email" required />
          </label>
          <label>
            Mot de passe
            <input
              name="password"
              type="password"
              minLength={register ? 12 : 1}
              maxLength={128}
              autoComplete={register ? "new-password" : "current-password"}
              required
            />
          </label>
          {register && (
            <p className="muted">
              12 caractères minimum. Vous choisirez séparément les usages de
              votre voix.
            </p>
          )}
          <button type="submit">
            {register ? "Créer mon compte" : "Se connecter"}
          </button>
        </form>
        <button className="subtle" onClick={() => setRegister(!register)}>
          {register ? "J’ai déjà un compte" : "Créer un compte"}
        </button>
        <p className="muted">
          Vous avez un lien d’invitation ? Ouvrez-le pour rejoindre sans compte.
        </p>
      </section>
    </div>
  );
}
function Dashboard({ me, action }: { me: Me; action: Action }) {
  const campaigns = useQuery({
    queryKey: ["campaigns"],
    queryFn: () => api<Campaign[]>("/campaigns"),
    enabled: !!me.user_id,
  });
  return (
    <>
      <div className="home-heading">
        <div>
          <p className="welcome">Bienvenue, {me.person.display_name}</p>
          <h1>
            Le prochain chapitre
            <br />
            <em>vous attend.</em>
          </h1>
        </div>
        <span className="folio-mark" aria-hidden="true">
          ✧
        </span>
      </div>
      <section className="campaign-hero">
        <div>
          <span className="hero-kicker">Le carnet de vos aventures</span>
          <h2>
            Des histoires qui
            <br />
            restent avec vous.
          </h2>
          <p>
            Rassemblez votre table. Retrouvez chaque voix,
            <br className="desktop-break" /> chaque scène et chaque secret de la
            partie.
          </p>
          <a className="hero-link" href="#campaigns">
            Retrouver mes campagnes <Icon name="arrow" size={18} />
          </a>
        </div>
        <span className="art-caption">Valombre, à l’heure bleue</span>
      </section>
      {!me.user_id ? (
        <p className="empty">
          Votre invitation vous donne accès à une partie précise. Rouvrez son
          lien enregistré.
        </p>
      ) : (
        <>
          <div className="title-row home-section-title" id="campaigns">
            <div>
              <h2>Vos campagnes</h2>
              <p className="muted">
                Un univers, une table, une histoire à partager.
              </p>
            </div>
            <Dialog.Root>
              <Dialog.Trigger asChild>
                <button>
                  <Icon name="plus" size={17} /> Nouvelle campagne
                </button>
              </Dialog.Trigger>
              <Dialog.Portal>
                <Dialog.Overlay className="dialog-overlay" />
                <Dialog.Content className="dialog-content">
                  <Dialog.Title>Une nouvelle aventure</Dialog.Title>
                  <Dialog.Description>
                    Donnez un nom à votre campagne. Vous pourrez ensuite
                    préparer une table et inviter vos joueurs.
                  </Dialog.Description>
                  <form
                    onSubmit={(e) => {
                      e.preventDefault();
                      const f = new FormData(e.currentTarget);
                      action(async () => {
                        const c = await api<Campaign>("/campaigns", "POST", {
                          name: f.get("name"),
                        });
                        navigate("/campaigns/" + c.id);
                      });
                    }}
                  >
                    <label>
                      Nom de la campagne
                      <input
                        name="name"
                        required
                        maxLength={160}
                        placeholder="Les brumes de Valombre"
                      />
                    </label>
                    <button>Créer la campagne</button>
                    <Dialog.Close asChild>
                      <button type="button" className="subtle">
                        Annuler
                      </button>
                    </Dialog.Close>
                  </form>
                </Dialog.Content>
              </Dialog.Portal>
            </Dialog.Root>
          </div>
          {campaigns.error && <p role="alert">{campaigns.error.message}</p>}
          {campaigns.isPending && (
            <p className="muted">Ouverture de vos carnets…</p>
          )}
          <div className="campaign-grid">
            {campaigns.data?.map((c, i) => (
              <Link key={c.id} to={"/campaigns/" + c.id}>
                <article className="campaign-card panel">
                  <div className="campaign-monogram">
                    <Icon name={i % 2 ? "compass" : "book"} size={28} />
                  </div>
                  <span className="badge">
                    {c.role === "owner"
                      ? "Maître de jeu"
                      : c.role === "player"
                        ? "Joueur"
                        : "Modération"}
                  </span>
                  <h2>{c.name}</h2>
                  <span className="campaign-open">
                    Ouvrir le carnet <Icon name="arrow" size={18} />
                  </span>
                </article>
              </Link>
            ))}
          </div>
          {campaigns.data?.length === 0 && (
            <p className="empty">
              Votre première aventure attend un nom. Créez une campagne pour
              commencer.
            </p>
          )}
        </>
      )}
    </>
  );
}

function CampaignPage({ id, action }: { id: string; action: Action }) {
  const campaign = useQuery({
    queryKey: ["campaign", id],
    queryFn: () => api<Campaign>("/campaigns/" + id),
  });
  const sessions = useQuery({
    queryKey: ["sessions", id],
    queryFn: () => api<Session[]>(`/campaigns/${id}/sessions`),
  });
  const chars = useQuery({
    queryKey: ["characters", id],
    queryFn: () =>
      api<{ id: string; name: string }[]>(`/campaigns/${id}/characters`),
  });
  const c = campaign.data;
  const manager = c && c.role !== "player";
  return (
    <>
      <Link to="/">← Campagnes</Link>
      <h1>{c?.name || "Campagne"}</h1>
      {c?.role === "owner" && (
        <OwnershipActions
          id={id}
          name={c.name}
          action={action}
          onDeleted={() => navigate("/")}
        />
      )}
      <div className="grid">
        {sessions.data?.map((s) => (
          <Link key={s.id} to={"/sessions/" + s.id}>
            <article className="panel">
              <span className={"badge " + s.status.toLowerCase()}>
                {statusLabels[s.status]}
              </span>
              <h2>{s.title}</h2>
              <p>
                {s.started_at
                  ? new Date(s.started_at).toLocaleDateString("fr-FR")
                  : "Lobby en préparation"}
              </p>
              <span>
                Rejoindre la table →
              </span>
            </article>
          </Link>
        ))}
      </div>
      {sessions.data?.length === 0 && (
        <p className="empty">Aucune partie pour le moment.</p>
      )}
      {manager && (
        <div className="grid">
          <section className="panel">
            <h2>Préparer une partie</h2>
            <form
              onSubmit={(e) => {
                e.preventDefault();
                const f = new FormData(e.currentTarget);
                action(async () => {
                  const s = await api<Session>(
                    `/campaigns/${id}/sessions`,
                    "POST",
                    {
                      title: f.get("title"),
                      knowledge_base_id: f.get("knowledgeBase") || undefined,
                      settings: {
                        retain_audio: f.get("retain") === "on",
                        audio_retention_days: Number(f.get("days") || 1),
                        remote_llm_opt_in: f.get("remote") === "on",
                      },
                    },
                  );
                  navigate("/sessions/" + s.id);
                });
              }}
            >
              <label>
                Titre
                <input name="title" required maxLength={160} />
              </label>
              <KnowledgeSelect />
              <label className="check">
                <input type="checkbox" name="retain" />
                Conserver l’audio (consentement individuel obligatoire)
              </label>
              <label>
                Rétention audio en jours
                <input
                  name="days"
                  type="number"
                  min={1}
                  max={30}
                  defaultValue={1}
                />
              </label>
              <label className="check">
                <input type="checkbox" name="remote" />
                Autoriser un LLM distant configuré (consentement de chacun)
              </label>
              <button>Créer le lobby</button>
            </form>
          </section>
          <section className="panel">
            <h2>Réglages</h2>
            <form
              onSubmit={(e) => {
                e.preventDefault();
                const f = new FormData(e.currentTarget);
                action(() =>
                  api(`/campaigns/${id}`, "PATCH", { name: f.get("name") }),
                );
              }}
            >
              <label>
                Nom
                <input
                  key={c?.name}
                  name="name"
                  defaultValue={c?.name}
                  required
                />
              </label>
              <button>Enregistrer</button>
            </form>
            {c?.role === "owner" && <Members id={id} action={action} />}
          </section>
        </div>
      )}
      <section className="panel">
        <h2>Personnages</h2>
        <div className="chips">
          {chars.data?.map((ch) => (
            <span className="badge" key={ch.id}>
              {ch.name}
            </span>
          ))}
        </div>
        <form
          className="inline"
          onSubmit={(e) => {
            e.preventDefault();
            const form = e.currentTarget;
            const f = new FormData(form);
            action(async () => {
              await api(`/campaigns/${id}/characters`, "POST", {
                name: f.get("name"),
              });
              form.reset();
            });
          }}
        >
          <label>
            Nom du personnage
            <input name="name" required maxLength={100} />
          </label>
          <button>Ajouter mon personnage</button>
        </form>
      </section>
    </>
  );
}
function Members({ id, action }: { id: string; action: Action }) {
  const members = useQuery({
    queryKey: ["members", id],
    queryFn: () =>
      api<{ id: string; email: string; role: string }[]>(
        `/campaigns/${id}/members`,
      ),
  });
  return (
    <>
      <h3>Droits de campagne</h3>
      {members.data?.map((m) => (
        <p key={m.id}>
          {m.email} · {m.role}{" "}
          {m.role !== "owner" && (
            <button
              className="subtle"
              onClick={() =>
                action(() => api(`/campaigns/${id}/members/${m.id}`, "DELETE"))
              }
            >
              Retirer
            </button>
          )}
        </p>
      ))}
      <form
        onSubmit={(e) => {
          e.preventDefault();
          const f = new FormData(e.currentTarget);
          action(() =>
            api(`/campaigns/${id}/members`, "PUT", {
              email: f.get("email"),
              role: f.get("role"),
            }),
          );
        }}
      >
        <label>
          Compte existant
          <input name="email" type="email" required />
        </label>
        <label>
          Rôle
          <select name="role">
            <option value="player">Joueur</option>
            <option value="co_gm">Co-MJ</option>
            <option value="moderator">Modérateur</option>
          </select>
        </label>
        <button>Attribuer le rôle</button>
      </form>
    </>
  );
}
function GuestJoin({ action }: { action: Action }) {
  const [token] = useState(() => location.hash.slice(1));
  useEffect(() => {
    history.replaceState({}, "", location.pathname);
  }, []);
  return (
    <section className="panel narrow">
      <p className="eyebrow">UNE PLACE À VOTRE TABLE</p>
      <h1>Rejoindre la partie</h1>
      <p>
        Un pseudo suffit pour entrer dans le lobby, sans compte ni validation du
        MD. Vous pourrez ensuite configurer votre microphone et votre voix.
      </p>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          const f = new FormData(e.currentTarget);
          action(async () => {
            const joined = await api<{ session_id: string }>(
              "/invitations/redeem",
              "POST",
              {
                token,
                display_name: f.get("name"),
                character_name: f.get("character") || null,
              },
            );
            navigate("/sessions/" + joined.session_id + "?setup=1");
          });
        }}
      >
        <label>
          Votre pseudo
          <input
            name="name"
            required
            maxLength={100}
            autoComplete="nickname"
            autoFocus
          />
        </label>
        <label>
          Votre personnage (facultatif)
          <input name="character" maxLength={100} />
        </label>
        <button disabled={!token}>
          Rejoindre et choisir mes consentements
        </button>
      </form>
      {!token && (
        <p role="alert">
          Lien incomplet. Demandez une nouvelle invitation au MJ.
        </p>
      )}
    </section>
  );
}
function Consents({ action }: { action: Action }) {
  const client = useQueryClient();
  const [pending, setPending] = useState(false);
  const policy = useQuery({
    queryKey: ["policy"],
    queryFn: () => api<{ scopes: Record<string, string> }>("/consents/policy"),
  });
  const consents = useQuery({
    queryKey: ["consents"],
    queryFn: () => api<{ scope: string; granted: boolean }[]>("/consents/me"),
  });
  return (
    <div className="consents">
      <h3>Mes consentements personnels</h3>
      {Object.entries(policy.data?.scopes || {}).map(([scope, text]) => {
        const active =
          consents.data?.some((c) => c.scope === scope && c.granted) || false;
        return (
          <label className="check" key={scope}>
            <input
              type="checkbox"
              checked={active}
              disabled={pending}
              onChange={(e) => {
                const granted = e.target.checked;
                const previous = consents.data;
                client.cancelQueries({ queryKey: ["consents"] });
                client.setQueryData(
                  ["consents"],
                  [
                    ...(previous || []).filter((c) => c.scope !== scope),
                    { scope, granted },
                  ],
                );
                setPending(true);
                action(async () => {
                  try {
                    await api("/consents", "POST", { scope, granted });
                  } catch (error) {
                    client.setQueryData(["consents"], previous);
                    throw error;
                  } finally {
                    setPending(false);
                  }
                });
              }}
            />
            <span>{text}</span>
          </label>
        );
      })}
      <p className="muted">
        L’empreinte vocale est facultative. Son retrait purge le profil. Le
        retrait de capture suspend les microphones qui vous entendent. Les
        extraits de référence expirent après 7 jours ; les profils invités sont
        temporaires (24 h).
      </p>
    </div>
  );
}
function Profile({ me, action }: { me: Me; action: Action }) {
  return (
    <>
      <p className="eyebrow">VOTRE IDENTITÉ AUTOUR DE LA TABLE</p>
      <h1>Ma voix, mes choix</h1>
      <div className="grid">
        <section className="panel">
          <h2>{me.person.display_name}</h2>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              action(() =>
                api("/me", "PATCH", {
                  display_name: new FormData(e.currentTarget).get("name"),
                }),
              );
            }}
          >
            <label>
              Pseudo
              <input
                name="name"
                defaultValue={me.person.display_name}
                required
              />
            </label>
            <button>Enregistrer</button>
          </form>
          <Consents action={action} />
        </section>
        <Enrollment action={action} />
      </div>
      <PersonalData me={me} action={action} onDeleted={() => navigate("/")} />
    </>
  );
}
function voiceComputeQuery() {
  const session = new URLSearchParams(location.search).get("session");
  return session ? `?session_id=${encodeURIComponent(session)}` : "";
}
function Enrollment({ action }: { action: Action }) {
  const profiles = useQuery({
    queryKey: ["voice"],
    queryFn: () =>
      api<
        {
          id: string;
          model_id: string;
          quality: Record<string, unknown>;
          samples: { id: string; retention_until: string }[];
        }[]
      >("/voice-profiles/me"),
  });
  const [attempt, setAttempt] = useState<string | null>(null);
  const [takes, setTakes] = useState(0);
  const [seconds, setSeconds] = useState(0);
  const [recording, setRecording] = useState(false);
  const [keep, setKeep] = useState(false);
  const [playback, setPlayback] = useState<string | null>(null);
  const [voiceTest, setVoiceTest] = useState<{
    status: string;
    score: number;
    speech_seconds: number;
  } | null>(null);
  const stopRef = useRef<((discard?: boolean) => void) | null>(null);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      stopRef.current?.(true);
    };
  }, []);
  useEffect(
    () => () => {
      if (playback) URL.revokeObjectURL(playback);
    },
    [playback],
  );
  async function take(testProfile?: string) {
    if ((!attempt && !testProfile) || recording) return;
    setVoiceTest(null);
    // Same processing as live capture (audio.ts, session tuning) so the voiceprint matches
    // what the pipeline will hear during the game.
    const media = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        ...getCaptureConstraints(),
      },
      video: false,
    });
    if (!mounted.current) {
      media.getTracks().forEach((track) => track.stop());
      return;
    }
    const ctx = new AudioContext();
    stopRef.current = () => {
      media.getTracks().forEach((track) => track.stop());
      ctx.close();
    };
    try {
      await ctx.audioWorklet.addModule("/audio/pcm-worklet.js");
    } catch (error) {
      stopRef.current();
      throw error;
    }
    if (!mounted.current) {
      stopRef.current();
      return;
    }
    const source = ctx.createMediaStreamSource(media);
    const node = new AudioWorkletNode(ctx, "dungeonbot-pcm");
    const gain = ctx.createGain();
    gain.gain.value = 0;
    source.connect(node);
    node.connect(gain);
    gain.connect(ctx.destination);
    await ctx.resume();
    setRecording(true);
    setSeconds(0);
    const chunks: ArrayBuffer[] = [];
    let count = 0;
    let stopped = false;
    const finish = (discard = false) => {
      if (stopped) return;
      stopped = true;
      media.getTracks().forEach((t) => t.stop());
      node.disconnect();
      ctx.close();
      if (discard || !mounted.current) {
        for (const chunk of chunks) new Uint8Array(chunk).fill(0);
        chunks.length = 0;
        return;
      }
      setRecording(false);
      const pcm = new Uint8Array(count * 2);
      let offset = 0;
      for (const chunk of chunks) {
        pcm.set(new Uint8Array(chunk), offset);
        offset += chunk.byteLength;
        new Uint8Array(chunk).fill(0);
      }
      chunks.length = 0;
      if (!testProfile) setPlayback(URL.createObjectURL(pcmWav(pcm.buffer)));
      action(async () => {
        try {
          if (testProfile) {
            const result = await api<{
              status: string;
              score: number;
              speech_seconds: number;
            }>(
              `/voice-profiles/${testProfile}/test${voiceComputeQuery()}`,
              "POST",
              pcm.buffer,
            );
            if (mounted.current) setVoiceTest(result);
            return;
          }
          const result = await api<{ takes: number }>(
            `/voice-profiles/enroll/${attempt}/takes`,
            "POST",
            pcm.buffer,
          );
          setTakes(result.takes);
        } finally {
          pcm.fill(0);
        }
      });
    };
    stopRef.current = finish;
    node.port.onmessage = ({ data }) => {
      if (stopped) return;
      chunks.push(data.pcm);
      count += data.pcm.byteLength / 2;
      setSeconds(count / 16000);
      if (count >= 10 * 16000) finish();
    };
  }
  return (
    <section className="panel">
      <h2>Reconnaître ma voix</h2>
      <p>
        Trois prises de 10 secondes, dans un lieu calme. Le GPU vérifiera au
        moins 20 secondes de parole effective, le bruit, le clipping et
        l’absence de voix mélangées.
      </p>
      <blockquote>
        « La vieille porte s’ouvre sur un escalier de pierre. Je demande à mes
        compagnons s’ils ont aperçu la lumière au fond du couloir. » Puis
        racontez librement votre personnage.
      </blockquote>
      {profiles.data?.map((p) => (
        <div key={p.id}>
          <span className="badge">Profil enregistré</span>
          <p className="muted">{p.model_id}</p>
          <button
            disabled={recording || !!attempt}
            onClick={() => action(() => take(p.id))}
          >
            Tester ma voix pendant 10 s
          </button>
          {p.samples.map((sample, index) => (
            <AudioPlayback
              key={sample.id}
              path={`/voice-samples/${sample.id}`}
              label={`Charger mon extrait de référence ${index + 1}`}
              expiresAt={sample.retention_until}
            />
          ))}
          <button
            className="danger"
            onClick={() =>
              action(() => api("/voice-profiles/" + p.id, "DELETE"))
            }
          >
            Supprimer mon empreinte et les extraits
          </button>
        </div>
      ))}
      {!attempt && recording && (
        <>
          <p role="status">Test vocal en cours · {seconds.toFixed(1)} s</p>
          <button onClick={() => stopRef.current?.()}>
            Terminer le test vocal
          </button>
        </>
      )}
      {voiceTest && (
        <p role="status">
          {voiceTest.status === "matched"
            ? "Échantillon compatible avec votre empreinte"
            : voiceTest.status === "unknown"
              ? "Correspondance insuffisante — identité inconnue"
              : voiceTest.status === "mixed_speech"
                ? "Plusieurs voix détectées — recommencez seul"
                : "Parole ou qualité insuffisante — recommencez dans un lieu calme"}
          . {voiceTest.speech_seconds.toFixed(1)} s de parole effective ·
          similarité {voiceTest.score.toFixed(3)}. Ce test compare uniquement
          votre propre profil et ne mesure pas la précision sur une partie.
        </p>
      )}
      {!attempt ? (
        <>
          <label className="check">
            <input
              type="checkbox"
              checked={keep}
              onChange={(e) => setKeep(e.target.checked)}
            />
            Conserver les extraits après extraction (consentement séparé requis)
          </label>
          <button
            disabled={recording}
            onClick={() =>
              action(async () => {
                const result = await api<{ attempt_id: string }>(
                  "/voice-profiles/enroll/start",
                  "POST",
                  { keep_reference_audio: keep },
                );
                setAttempt(result.attempt_id);
                setTakes(0);
              })
            }
          >
            Commencer un enrôlement
          </button>
        </>
      ) : (
        <>
          <p>
            {takes} prise(s) envoyée(s) · {seconds.toFixed(1)} s capturées sur
            cette prise
          </p>
          <progress max={10} value={seconds} aria-label="Durée capturée" />
          {recording ? (
            <button onClick={() => stopRef.current?.()}>
              Terminer la prise
            </button>
          ) : (
            <button disabled={takes >= 6} onClick={() => action(() => take())}>
              Enregistrer une prise de 10 s
            </button>
          )}
          {playback && <audio controls src={playback} />}
          <button
            disabled={recording || takes < 3}
            onClick={() =>
              action(async () => {
                await api(
                  `/voice-profiles/enroll/complete${voiceComputeQuery()}`,
                  "POST",
                  {
                    attempt_id: attempt,
                  },
                );
                setAttempt(null);
                setPlayback(null);
              })
            }
          >
            Valider la qualité et créer mon empreinte
          </button>
          <button
            className="subtle"
            disabled={recording}
            onClick={() => setAttempt(null)}
          >
            Recommencer
          </button>
        </>
      )}
    </section>
  );
}
function AdminLink({ navigate }: { navigate: (path: string) => void }) {
  const [error, setError] = useState("");
  useEffect(() => {
    const [sessionId, token] = location.hash.slice(1).split(".");
    history.replaceState({}, "", location.pathname);
    if (!sessionId || !token) {
      setError("Lien organisateur incomplet.");
      return;
    }
    api<{ session_id: string }>("/admin-link/redeem", "POST", {
      session_id: sessionId,
      token,
    })
      .then((result) => {
        window.dispatchEvent(new Event("dungeonbot-auth-changed"));
        navigate("/sessions/" + result.session_id);
      })
      .catch((failure) => setError((failure as Error).message));
  }, []);
  return (
    <section className="panel narrow">
      {error ? <p role="alert">{error}</p> : <p>Ouverture du lobby…</p>}
    </section>
  );
}
const micOnKey = (sessionId: string, personId: string) =>
  `dungeonbot.mic-on:${sessionId}:${personId}`;
/** A browser that wants a gesture may leave the audio start pending for ever: that counts as a refusal. */
const withinMicDelay = (opening: Promise<void>) =>
  Promise.race([
    opening,
    new Promise<void>((_, refuse) =>
      setTimeout(() => refuse(new Error("Micro en attente")), 4000),
    ),
  ]);

function PhonePlayers({
  sessionId,
  players,
  ready,
  total,
  micMissing,
  micLive,
  onMic,
}: {
  sessionId: string;
  players: Seat[];
  ready: number;
  total: number;
  micMissing: boolean;
  micLive: boolean;
  onMic: () => void;
}) {
  const link = localStorage.getItem(tableLinkKey(sessionId));
  return (
    <section className="panel phone-players" aria-label="Joueurs sur ce téléphone">
      <h2>Sur ce téléphone</h2>
      <ul>
        {players.map((p) => (
          <li key={p.id}>
            <strong>{p.player}</strong>
            {p.character ? ` · ${p.character}` : p.role === "gm" ? " · MJ" : ""}{" "}
            <span className={p.voice_enrolled ? "badge" : "muted"}>
              {p.voice_enrolled ? "✓ voix" : "empreinte manquante"}
            </span>
          </li>
        ))}
      </ul>
      <div className="lobby-invite-actions">
        {micMissing && !micLive && (
          <button onClick={onMic}>Activer le micro de ce téléphone</button>
        )}
        {link && (
          <button
            className="subtle"
            onClick={() => {
              location.href = "/t#" + link;
            }}
          >
            + Ajouter un joueur sur ce téléphone
          </button>
        )}
      </div>
      <p className="muted">
        {ready}/{total} joueurs prêts à la table. Posez le téléphone à 30-50 cm
        des joueurs, écran allumé.
      </p>
    </section>
  );
}
function SessionPage({
  id,
  me,
  action,
}: {
  id: string;
  me: Me;
  action: Action;
}) {
  const client = useQueryClient();
  const session = useQuery({
    queryKey: ["session", id],
    queryFn: () => api<Session>("/sessions/" + id),
    refetchInterval: 2000,
  });
  const gpu = useQuery({
    queryKey: ["gpu", id],
    queryFn: () => api<Health>(`/sessions/${id}/compute`),
    refetchInterval: 5000,
  });
  const [workspace, setWorkspace] = useState<WorkspaceArea>("play");
  // Table-link lobbies open on the lobby chat; the admin's "Vue complète" keeps the full lobby.
  const [simple, setSimple] = useState(
    () => localStorage.getItem("dungeonbot.full-view") !== "1",
  );
  const [joining, setJoining] = useState(
    () => new URLSearchParams(location.search).get("setup") === "1",
  );
  const extensions = usePlugins(id);
  const copilotEnabled = !!extensions.data?.items.some(
    (p) => p.id === "gm-assistant" && p.enabled,
  );
  const [filter, setFilter] = useState("ALL");
  const [search, setSearch] = useState("");
  const [speaker, setSpeaker] = useState("ALL");
  const [query, setQuery] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => setQuery(search), 250);
    return () => clearTimeout(timer);
  }, [search]);
  const filters = { query, category: filter, person: speaker };
  const transcript = useTimeline(id, filters);
  const { connection, gap } = transcript;
  const [inviteURL, setInviteURL] = useState("");
  const [capture, setCapture] = useState<CaptureState>({
    status: "Microphone arrêté",
    level: 0,
    warning: null,
  });
  const mic = useRef<Microphone | null>(null);
  const [deviceId, setDeviceId] = useState<string | null>(null);
  const [micNeedsTap, setMicNeedsTap] = useState(false);
  const [group, setGroup] = useState<string[]>([]);
  const clientTuning = useClientTuning(
    id,
    session.data?.settings,
    !!session.data?.can_manage,
  );
  // Prepared table: players seated on this phone (holder + companions) share its microphone.
  const phone = useQuery({
    queryKey: ["phone", id],
    queryFn: () =>
      api<{ players: Seat[]; seats_total: number; seats_ready: number }>(
        `/sessions/${id}/phone`,
      ),
    enabled: !!session.data,
    refetchInterval: 8000,
    retry: false,
  });
  const phonePlayers = phone.data?.players || [];
  const companions = phonePlayers
    .filter((p) => p.person_id !== me.person.id && p.participant_id)
    .map((p) => p.participant_id as string);
  useEffect(() => {
    if (companions.length)
      setGroup((current) => Array.from(new Set([...current, ...companions])));
  }, [companions.join(",")]);
  useEffect(() => {
    // Capture constraints come from the session tuning (client fields); a change prompts a mic restart.
    void mic.current?.setConstraints(captureConstraints(clientTuning));
  }, [
    clientTuning.capture_echo_cancellation,
    clientTuning.capture_noise_suppression,
    clientTuning.capture_auto_gain,
  ]);
  useEffect(() => {
    const m = new Microphone(setCapture);
    m.constraints = captureConstraints(clientTuning);
    mic.current = m;
    return () => {
      m.dispose();
    };
  }, [id]);
  const s = session.data;
  const openedWorkspace = useRef(false);
  useEffect(() => {
    if (!s || openedWorkspace.current) return;
    openedWorkspace.current = true;
    if (joining || ["DRAFT", "READY"].includes(s.status))
      setWorkspace("settings");
    if (joining) history.replaceState({}, "", location.pathname);
  }, [s]);
  const restoredDevice = useRef(false);
  const appliedPrivacy = useRef(0);
  useEffect(() => {
    if (
      !s ||
      transcript.privacyEpoch === appliedPrivacy.current ||
      s.last_seq < transcript.privacySeq
    )
      return;
    appliedPrivacy.current = transcript.privacyEpoch;
    setGroup((current) =>
      current.filter((pid) =>
        s.participants.some(
          (participant) => participant.participant_id === pid,
        ),
      ),
    );
    if (deviceId && !s.devices.some((device) => device.id === deviceId)) {
      mic.current?.pause();
      setDeviceId(null);
      localStorage.removeItem(`dungeonbot.device:${id}:${me.person.id}`);
      mic.current?.update({
        warning:
          "Un microphone partagé a été effacé. Préparez à nouveau votre microphone et son groupe.",
      });
    }
  }, [
    s,
    deviceId,
    id,
    me.person.id,
    transcript.privacyEpoch,
    transcript.privacySeq,
  ]);
  useEffect(() => {
    if (!restoredDevice.current && s?.own_participant_id) {
      restoredDevice.current = true;
      const saved = localStorage.getItem(
        `dungeonbot.device:${id}:${me.person.id}`,
      );
      const existing = s.devices.find(
        (d) =>
          d.id === saved && d.owner_participant_id === s.own_participant_id,
      );
      if (existing) {
        setGroup(
          existing.participant_ids.filter(
            (pid) => pid !== s.own_participant_id,
          ),
        );
        // A reload during the game: the microphone comes back by itself if the browser allows it.
        // A muted one stays off, and a gesture may be required; the session stays LIVE either way.
        if (
          s.status === "LIVE" &&
          sessionStorage.getItem(micOnKey(id, me.person.id))
        )
          void withinMicDelay(mic.current!.prepare())
            .then(() => setDeviceId(existing.id))
            .catch(() => setMicNeedsTap(true));
      }
    }
  }, [s, id, me.person.id]);
  useEffect(() => {
    // Remembered only while it records: muting it, or stopping it, is a choice a reload must not undo.
    // Per tab: a reload brings it back, but a second tab must not fight the first for the device.
    if (!deviceId) return;
    if (capture.muted || !mic.current?.enabled)
      sessionStorage.removeItem(micOnKey(id, me.person.id));
    else {
      sessionStorage.setItem(micOnKey(id, me.person.id), "1");
      setMicNeedsTap(false);
    }
  }, [deviceId, capture, id, me.person.id]);
  // A failed poll during a network outage must not stop the capture or hide the lobby:
  // only a real refusal from the server does.
  const refused =
    session.error instanceof APIError &&
    [401, 403, 404, 410].includes(session.error.status);
  useEffect(() => {
    if (refused) {
      mic.current?.pause();
      return;
    }
    if (s?.status === "LIVE" && deviceId && !mic.current?.enabled)
      mic.current?.connect(id, deviceId);
    else if (s && s.status !== "LIVE" && mic.current?.enabled) {
      if (s.status === "PAUSED") mic.current.suspendSession();
      else mic.current.pause();
    }
  }, [s?.status, deviceId, id, refused]);
  if (session.error && (refused || !s))
    return <p role="alert">{session.error.message}</p>;
  if (!s) return <p>Chargement de la table…</p>;
  const rows = (transcript.data || []).filter((u) =>
    matchesFilters(u, filters),
  );
  async function prepare() {
    await mic.current!.prepare();
    const ids = Array.from(new Set([s!.own_participant_id!, ...group]));
    const device = await api<{ id: string }>(
      `/sessions/${id}/devices`,
      "POST",
      {
        name: "Micro de " + me.person.display_name,
        participant_ids: ids,
        device_id:
          s!.devices.find(
            (d) =>
              d.id ===
                (deviceId ||
                  localStorage.getItem(
                    `dungeonbot.device:${id}:${me.person.id}`,
                  )) && d.owner_participant_id === s!.own_participant_id,
          )?.id || null,
      },
    );
    await api(`/sessions/${id}/devices/${device.id}`, "PATCH", {
      status: "READY",
    });
    localStorage.setItem(`dungeonbot.device:${id}:${me.person.id}`, device.id);
    setDeviceId(device.id);
    if (s!.status === "LIVE" && !mic.current!.enabled)
      await mic.current!.connect(id, device.id);
  }
  const tableMode =
    !!(s.settings as Record<string, unknown>).table_mode ||
    phonePlayers.length > 0;
  if (simple && tableMode)
    return (
      <LobbyChat
        session={s}
        utterances={rows}
        personId={me.person.id}
        gpuReady={!!gpu.data?.ready}
        players={phonePlayers}
        capture={capture}
        micOn={!!deviceId && !!mic.current?.enabled}
        micNeedsTap={micNeedsTap}
        muted={!!capture.muted}
        onMic={prepare}
        onMute={() => mic.current?.setMuted(!mic.current.muted)}
        onMicStop={() => {
          if (!deviceId) return;
          mic.current?.pause();
          setDeviceId(null);
        }}
        onFull={() => {
          localStorage.setItem("dungeonbot.full-view", "1");
          setSimple(false);
        }}
      />
    );
  return (
    <>
      {tableMode && (
        <button
          className="text-button"
          onClick={() => {
            localStorage.removeItem("dungeonbot.full-view");
            setSimple(true);
          }}
        >
          ← Vue simple
        </button>
      )}
      <Link to={me.user_id ? "/campaigns/" + s.campaign_id : "/profile"}>
        ← {me.user_id ? "Campagne" : "Ma voix"}
      </Link>
      <section className="session-hero">
        <div>
          <div className="hero-kicker">
            <span className={"status-beacon " + s.status.toLowerCase()} />
            {statusLabels[s.status]}
            <span className="hero-divider">/</span>
            {s.can_manage
              ? "Votre écran de maître de jeu"
              : "Votre table d’aventure"}
          </div>
          <h1>{s.title}</h1>
          <p>
            {s.participants.length} personnes autour de la table <span>·</span>{" "}
            {s.can_manage
              ? "Vous êtes maître de jeu"
              : "Bienvenue dans l’aventure"}
          </p>
        </div>
        <span className="hero-ornament" aria-hidden="true">
          <Icon name="compass" size={66} />
        </span>
      </section>
      <RecordingNotice
        enabled={clientTuning.archive_enabled}
        audio={clientTuning.archive_audio}
        live={s.status === "LIVE"}
      />
      <CalibrationBanner session={s} />
      {phonePlayers.length > 0 && (
        <PhonePlayers
          sessionId={id}
          players={phonePlayers}
          ready={phone.data!.seats_ready}
          total={phone.data!.seats_total}
          micMissing={
            !deviceId ||
            companions.some(
              (pid) =>
                !s.devices
                  .find((d) => d.id === deviceId)
                  ?.participant_ids.includes(pid),
            )
          }
          micLive={!!mic.current?.enabled}
          onMic={() => action(prepare)}
        />
      )}
      <div className="session-presence">
        <span>
          <span
            className={
              connection === "Chronique connectée"
                ? "connection-dot"
                : "connection-dot pending"
            }
          />
          {connection}
        </span>
        <button
          className="text-button"
          onClick={() => setWorkspace("settings")}
        >
          <Icon name="voice" size={15} /> {capture.status}
        </button>
        {s.can_manage && copilotEnabled && (
          <HelpLauncher
            key={`${id}:${transcript.privacyEpoch}`}
            session={s}
            ready={gpu.data?.ready && gpu.data.compute_mode === "local_host"}
          />
        )}
        <span className="presence-role">
          <Icon name="shield" size={15} />
          {s.can_manage ? "Écran du MD" : "Espace joueur"}
        </span>
      </div>
      {s.can_manage && (
        <section className="panel controls">
          <span className="control-caption">
            <Icon name="compass" size={16} /> Conduire la partie
          </span>
          {s.status === "DRAFT" && (
            <button
              onClick={() => action(() => api(`/sessions/${id}/ready`, "POST"))}
            >
              Préparer le démarrage
            </button>
          )}
          {s.status === "READY" && (
            <button
              disabled={!gpu.data?.ready}
              onClick={() => action(() => api(`/sessions/${id}/start`, "POST"))}
            >
              Démarrer la partie
            </button>
          )}
          {s.status === "LIVE" && (
            <button
              onClick={() => action(() => api(`/sessions/${id}/pause`, "POST"))}
            >
              Mettre en pause
            </button>
          )}
          {s.status === "PAUSED" && (
            <button
              disabled={!gpu.data?.ready}
              onClick={() =>
                action(() => api(`/sessions/${id}/resume`, "POST"))
              }
            >
              Reprendre la partie
            </button>
          )}
          {["LIVE", "PAUSED"].includes(s.status) && (
            <button
              className="danger"
              onClick={() =>
                confirm(STOP_CONFIRM) &&
                action(() => api(`/sessions/${id}/stop`, "POST"))
              }
            >
              Arrêter
            </button>
          )}
          {["STOPPING", "ENDED"].includes(s.status) && (
            <button
              onClick={() =>
                action(() => api(`/sessions/${id}/restart`, "POST"))
              }
            >
              Relancer
            </button>
          )}
          <LobbyInvite id={id} disabled={false} />
          <details className="invitation-history">
            <summary>Invitations</summary>
            <Invitations id={id} action={action} />
          </details>
        </section>
      )}
      {s.can_manage && <TableSeatsPanel session={s} />}
      {s.can_manage && <GameContextPanel session={s} />}
      {s.can_manage && (
        <TableConsole key={`${id}:${transcript.privacyEpoch}`} session={s} />
      )}
      <SessionTabs session={s} value={workspace} onChange={setWorkspace} />
      <div className="session-workspace" hidden={workspace !== "settings"}>
        {joining && (
          <section
            className="join-setup"
            aria-label="Préparer ma participation"
          >
            <h2>Bienvenue à la table</h2>
            <p>
              Acceptez la capture dans vos consentements, puis autorisez et
              testez votre microphone. Vous pouvez aussi configurer votre voix
              pour être reconnu.
            </p>
            <div className="lobby-invite-actions">
              <Link to={`/profile?session=${id}`}>
                Configurer ma voix (facultatif)
              </Link>
              <button
                className="subtle"
                onClick={() => {
                  setJoining(false);
                  setWorkspace("play");
                }}
              >
                Aller à la partie
              </button>
            </div>
          </section>
        )}
        <div className="record-bar" role="status">
          <span
            className={
              s.status === "LIVE" && capture.status === "CAPTURE EN COURS"
                ? "record-dot"
                : ""
            }
          >
            ●
          </span>
          <strong>{capture.status}</strong>
          <meter
            aria-live="off"
            min={0}
            max={0.3}
            value={capture.level}
            aria-label="Niveau du microphone"
          />
          <span aria-live="off">
            Niveau :{" "}
            {capture.level > 0
              ? Math.round(20 * Math.log10(capture.level)) + " dBFS"
              : "silence"}
          </span>
          <span>{connection}</span>
          <span>
            GPU :{" "}
            {gpu.data?.ready
              ? gpu.data.mode === "demo"
                ? "DÉMO — texte synthétique"
                : "prêt"
              : "indisponible"}
          </span>
        </div>
        <p className="muted">
          Gardez l’écran allumé et cette page au premier plan. Safari/iOS peut
          suspendre l’audio quand l’écran se verrouille, y compris en PWA.
        </p>
        {(capture.warning || gap) && (
          <p className="alert" role="alert">
            {capture.warning || gap}
          </p>
        )}
        {s.settings.remote_llm_opt_in && (
          <p className="alert">
            Autorisation d’envoi distant dans ce lobby. Prestataire actif :{" "}
            {gpu.data?.remote_llm?.provider ||
              "prestataire non annoncé — ne donnez pas ce consentement"}
          </p>
        )}
        <div className="grid lobby-grid">
          <PluginSettings session={s} />
          <PluginSlot
            slot="lobby"
            area="settings"
            session={s}
            personId={me.person.id}
            privacyEpoch={transcript.privacyEpoch}
          />
          {s.can_manage && gpu.data?.compute_mode === "local_host" && (
            <LocalAssistant
              key={`${id}:${transcript.privacyEpoch}`}
              id={id}
              ready={gpu.data.ready}
            />
          )}
          <LocalHost
            id={id}
            health={gpu.data}
            canManage={s.can_manage}
            canSupplyCompute={s.can_supply_compute}
            status={s.status}
            refresh={() => client.invalidateQueries()}
          />
          <section className="panel">
            <h2>Autour de la table</h2>
            <p className="muted">
              MJ, fournisseur de calcul et joueur sont des rôles cumulables. Le
              fournisseur n’obtient pas les droits du MJ.
            </p>
            {s.participants.map((p) => (
              <div className="person-row" key={p.participant_id}>
                <span className="avatar">
                  {p.person.display_name.slice(0, 1)}
                </span>
                <div>
                  <strong>{p.person.display_name}</strong>
                  <LobbyRoles
                    id={id}
                    participant={p}
                    own={p.participant_id === s.own_participant_id}
                    canManage={s.can_manage}
                    refresh={() => client.invalidateQueries()}
                  />
                  <p>
                    {p.character_name || "Sans personnage"} ·{" "}
                    {p.voice_enrolled
                      ? "empreinte enregistrée"
                      : "identification incertaine"}{" "}
                    ·{" "}
                    {p.capture_consent
                      ? "capture acceptée"
                      : "capture non acceptée"}
                  </p>
                </div>
                {p.participant_id !== s.own_participant_id && (
                  <label className="check">
                    <input
                      type="checkbox"
                      checked={group.includes(p.participant_id)}
                      disabled={!!deviceId && !!mic.current?.enabled}
                      onChange={(e) =>
                        setGroup(
                          e.target.checked
                            ? [...group, p.participant_id]
                            : group.filter((x) => x !== p.participant_id),
                        )
                      }
                    />
                    Audible derrière mon micro
                  </label>
                )}
              </div>
            ))}
            <label>
              Mon personnage
              <select
                value={
                  s.participants.find(
                    (p) => p.participant_id === s.own_participant_id,
                  )?.character_id || ""
                }
                onChange={(e) =>
                  action(() =>
                    api(
                      `/sessions/${id}/participants/${s.own_participant_id}`,
                      "PATCH",
                      { character_id: e.target.value || null },
                    ),
                  )
                }
              >
                <option value="">Sans personnage</option>
                {s.characters.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name}
                  </option>
                ))}
              </select>
            </label>
            {!s.own_participant_id && (
              <button
                onClick={() =>
                  action(() => api(`/sessions/${id}/participants`, "POST"))
                }
              >
                Rejoindre comme participant
              </button>
            )}
            <h3>Appareils partagés</h3>
            {s.devices.map((d) => (
              <p key={d.id}>
                <strong>{d.name}</strong> · {d.status}
                <br />
                <span className="muted">
                  {d.participant_ids
                    .map(
                      (pid) =>
                        s.participants.find((p) => p.participant_id === pid)
                          ?.person.display_name || "absent",
                    )
                    .join(" + ")}
                </span>
              </p>
            ))}
            {s.status !== "ENDED" && (
              <>
                <button
                  disabled={
                    !s.own_participant_id ||
                    (!!deviceId && !!mic.current?.enabled)
                  }
                  onClick={() => action(prepare)}
                >
                  Autoriser et tester mon microphone
                </button>
                {deviceId && (
                  <button
                    className="subtle"
                    onClick={() =>
                      action(async () => {
                        mic.current?.pause();
                        await api(
                          `/sessions/${id}/devices/${deviceId}`,
                          "PATCH",
                          { status: "REGISTERED" },
                        );
                      })
                    }
                  >
                    Arrêter ce microphone
                  </button>
                )}
                {deviceId && (
                  <button
                    className="subtle"
                    onClick={() => mic.current?.setMuted(!mic.current.muted)}
                  >
                    {capture.muted
                      ? "Reprendre mon enregistrement"
                      : "Mettre mon enregistrement en pause"}
                  </button>
                )}
                <button
                  className="subtle"
                  onClick={() => action(() => mic.current!.resumeContext())}
                >
                  Reprendre le micro suspendu
                </button>
              </>
            )}
            <button
              className="subtle"
              onClick={() =>
                action(async () => {
                  const invite = await api<{ url: string }>(
                    `/sessions/${id}/participants/guest`,
                    "POST",
                  );
                  setInviteURL(invite.url);
                })
              }
            >
              Inviter une personne près de mon téléphone
            </button>
            <p className="muted">
              Chaque adulte consent personnellement via son lien. Sur un
              téléphone partagé, ouvrez une fenêtre privée puis revenez au
              compte du micro.
            </p>
          </section>
          <section className="panel">
            <Consents action={action} />
            <Link to={`/profile?session=${id}`}>
              Enregistrer ou supprimer ma voix →
            </Link>
          </section>
        </div>
      </div>
      {inviteURL && (
        <section className="panel invitation">
          <h2>Invitation individuelle</h2>
          <Suspense fallback={<span>Préparation du QR code…</span>}>
            <QRCodeSVG value={inviteURL} size={140} />
          </Suspense>
          <a href={inviteURL}>{inviteURL}</a>
          <button onClick={() => navigator.clipboard.writeText(inviteURL)}>
            Copier le lien
          </button>
          <p>Une utilisation. Ne partagez pas ce lien publiquement.</p>
        </section>
      )}
      {!["play", "settings"].includes(workspace) && (
        <div className="focused-workspace">
          <PluginSlot
            slot="lobby"
            area={workspace}
            session={s}
            personId={me.person.id}
            privacyEpoch={transcript.privacyEpoch}
          />
        </div>
      )}
      <div className="play-layout" hidden={workspace !== "play"}>
        <div className="live-workspace">
          <section className="panel transcript">
            <div className="title-row">
              <h2>
                <span aria-hidden="true">#</span> La chronique
              </h2>
              <div className="chips">
                {["json", "md", "txt"].map((format) => (
                  <a
                    key={format}
                    href={`/api/v1/sessions/${id}/export?format=${format}`}
                    download
                  >
                    Exporter {format.toUpperCase()}
                  </a>
                ))}
              </div>
            </div>
            <details className="transcript-filters">
              <summary>Rechercher et filtrer la chronique</summary>
              <div className="filters">
                <label>
                  Catégorie
                  <select
                    value={filter}
                    onChange={(e) => setFilter(e.target.value)}
                  >
                    <option value="ALL">Tout</option>
                    {Object.entries(labels).map(([v, l]) => (
                      <option key={v} value={v}>
                        {l}
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  Personne
                  <select
                    value={speaker}
                    onChange={(e) => setSpeaker(e.target.value)}
                  >
                    <option value="ALL">Tout le monde</option>
                    <option value="UNKNOWN">Inconnu</option>
                    {s.participants.map((p) => (
                      <option key={p.person.id} value={p.person.id}>
                        {p.person.display_name}
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  Rechercher
                  <input
                    value={search}
                    maxLength={200}
                    onChange={(e) => setSearch(e.target.value)}
                    placeholder="Un lieu, une réplique…"
                  />
                </label>
              </div>
            </details>
            <p className="muted transcript-count">
              {transcript.data?.length || 0} réplique(s) chargée(s)
            </p>
            {transcript.hasOlder && (
              <button
                disabled={transcript.loadingOlder}
                className="subtle"
                onClick={() => action(transcript.loadOlder)}
              >
                {transcript.loadingOlder
                  ? "Chargement…"
                  : "Charger les répliques antérieures"}
              </button>
            )}
            {!rows.length && (
              <p className="empty">
                {query.trim() || filter !== "ALL" || speaker !== "ALL"
                  ? "Aucune réplique ne correspond à cette recherche."
                  : "Les premières répliques apparaîtront ici. Aucune transcription inventée lorsque le GPU est indisponible."}
              </p>
            )}
            <PrivateChannel
              key={`${id}:${transcript.privacyEpoch}`}
              session={s}
              personId={me.person.id}
              muted={!!capture.muted}
              onToggleCapture={
                deviceId && s.status !== "ENDED"
                  ? () => mic.current?.setMuted(!mic.current.muted)
                  : undefined
              }
            />
            {s.own_participant_id && ["LIVE", "PAUSED"].includes(s.status) && (
              <VoiceQuestion
                key={`${id}:${transcript.privacyEpoch}`}
                session={s}
                personId={me.person.id}
                players={phonePlayers}
              />
            )}
            <TranscriptRows
              copilotEnabled={copilotEnabled}
              key={`${id}:${transcript.privacyEpoch}:${filter}:${speaker}:${query}`}
              rows={rows}
              session={s}
              action={action}
            />
          </section>
        </div>
        <aside className="play-sidebar" aria-label="Aide à la partie">
          <TableOverview session={s} onChange={setWorkspace} />
          <PluginSlot
            slot="timeline"
            session={s}
            personId={me.person.id}
            privacyEpoch={transcript.privacyEpoch}
          />
          <ParticipantsPreview session={s} onChange={setWorkspace} />
        </aside>
      </div>
      <div hidden={workspace !== "settings"}>
        <SessionData
          key={`${id}:${s.version}:${transcript.privacyEpoch}`}
          session={s}
          action={action}
          onDeleted={() =>
            navigate(me.user_id ? `/campaigns/${s.campaign_id}` : "/profile")
          }
        />
      </div>
    </>
  );
}
function Invitations({ id, action }: { id: string; action: Action }) {
  const invitations = useQuery({
    queryKey: ["invitations", id],
    queryFn: () =>
      api<
        {
          id: string;
          uses: number;
          max_uses: number;
          revoked: boolean;
          expires_at: string;
        }[]
      >(`/sessions/${id}/invitations`),
  });
  return (
    <div>
      {invitations.data?.map((i) => (
        <p key={i.id}>
          Invitation · {i.uses}/{i.max_uses} ·{" "}
          {new Date(i.expires_at).toLocaleString("fr-FR")}{" "}
          {i.revoked ? (
            "révoquée"
          ) : (
            <button
              className="subtle"
              onClick={() =>
                action(() =>
                  api(`/sessions/${id}/invitations/${i.id}`, "DELETE"),
                )
              }
            >
              Révoquer
            </button>
          )}
        </p>
      ))}
    </div>
  );
}
function UtteranceRow({
  u,
  session,
  action,
  onEdit,
  copilotEnabled,
}: {
  u: Utterance;
  session: Session;
  action: Action;
  onEdit: (u: Utterance) => void;
  copilotEnabled?: boolean;
}) {
  const p = session.participants.find((p) => p.person.id === u.person_id);
  const primarySource =
    u.sources.find((source) => source.stream_id === u.primary_stream_id) ||
    u.sources[0];
  const captureDevice = session.devices.find(
    (device) => device.id === primarySource?.stream_id,
  );
  const speakerNumber =
    primarySource?.local_speaker_id &&
    /^\d+$/.test(primarySource.local_speaker_id)
      ? Number(primarySource.local_speaker_id) + 1
      : null;
  const anonymousVoice = speakerNumber
    ? `Voix ${speakerNumber} · ${captureDevice?.name || "microphone"}`
    : "Inconnu";
  const character = session.characters.find((c) => c.id === u.character_id);
  const [audit, setAudit] = useState<
    { revision: number; text: string; source_type: string }[] | null
  >(null);
  const discarded = isDiscarded(u);
  return (
    <article
      className={
        "utterance " +
        (u.status === "PARTIAL" ? "partial " : "") +
        (discarded ? "discarded" : "")
      }
      data-category={u.category}
      data-discarded={discarded ? "true" : undefined}
    >
      <div className="utterance-line">
        <time>
          {[
            Math.floor(u.start_ms / 3600000),
            Math.floor(u.start_ms / 60000) % 60,
            Math.floor(u.start_ms / 1000) % 60,
          ]
            .map((part) => String(part).padStart(2, "0"))
            .join(":")}
        </time>
        <strong
          className="utterance-speaker"
          title={
            character
              ? `${character.name} · ${p?.person.display_name || anonymousVoice}`
              : p?.person.display_name || anonymousVoice
          }
        >
          {character?.name ||
            p?.person.display_name ||
            (speakerNumber ? `Voix ${speakerNumber}` : anonymousVoice)}
        </strong>
        <p className="utterance-text">
          {!["IN_CHARACTER", "UNKNOWN"].includes(u.category) && (
            <span className="utterance-category">{labels[u.category]} </span>
          )}
          {u.text ||
            "Fragment de voix simultanée non séparé — attribution à vérifier."}
          {u.status === "HUMAN_CORRECTED" && (
            <span className="utterance-status"> · Corrigée</span>
          )}
          {u.status === "PARTIAL" && (
            <span className="utterance-status"> · Provisoire</span>
          )}
          {discarded && <span className="utterance-status"> · Écartée</span>}
          {u.needs_review && !discarded && (
            <span className="uncertain"> · À vérifier</span>
          )}
          {u.overlap && <span className="uncertain"> · Voix simultanées</span>}
        </p>
      </div>
      <details className="utterance-tools">
        <summary
          aria-label="Sources et corrections"
          title="Sources et corrections"
        >
          ⋯
        </summary>
        <div className="utterance-context">
          {p?.person.display_name || anonymousVoice}
          {character && ` · ${character.name}`} · {labels[u.category]}
          {u.status === "HUMAN_CORRECTED" &&
            u.needs_review &&
            " · Attribution contestée"}
        </div>
        <UtteranceDetails u={u} session={session} />
        <div className="utterance-foot">
          <span>
            {u.sources.length} source(s) · confiance{" "}
            {(100 * u.speaker_confidence).toFixed(0)} %
          </span>
          <button
            className="subtle"
            onClick={() =>
              action(async () =>
                setAudit(
                  await api(
                    `/sessions/${session.id}/utterances/${u.utterance_id}/revisions`,
                  ),
                ),
              )
            }
          >
            Voir les révisions
          </button>
          {session.can_manage && (
            <button className="subtle" onClick={() => onEdit(u)}>
              Corriger
            </button>
          )}
          {u.status !== "PARTIAL" &&
            session.participants.some(
              (person) =>
                person.participant_id === session.own_participant_id &&
                person.person.id === u.person_id,
            ) && (
              <button
                className="subtle"
                onClick={() =>
                  action(() =>
                    api(
                      `/sessions/${session.id}/utterances/${u.utterance_id}/attribution-report`,
                      "POST",
                      { expected_revision: u.revision },
                    ),
                  )
                }
              >
                Ce n’est pas moi
              </button>
            )}
        </div>
        {copilotEnabled && session.settings.retain_audio && (
          <AudioPlayback
            path={`/sessions/${session.id}/copilot/utterances/${u.utterance_id}/audio`}
            label="Réécouter ce passage"
          />
        )}
        {audit && (
          <details className="utterance-audit" open>
            <summary>ASR brut et audit</summary>
            {audit.map((r) => (
              <p key={r.revision}>
                v{r.revision} · {r.source_type} : {r.text}
              </p>
            ))}
          </details>
        )}
      </details>
    </article>
  );
}
function Admin() {
  const status = useQuery({
    queryKey: ["admin"],
    queryFn: () =>
      api<{
        app_mode: string;
        gpu: Health;
        privacy: { pending_worker_commands: number; failure: string | null };
      }>("/admin/status"),
    refetchInterval: 5000,
  });
  return (
    <>
      <h1>État des services</h1>
      {status.error && <p role="alert">{status.error.message}</p>}
      <section className="panel">
        <p>Mode : {status.data?.app_mode}</p>
        <p>GPU : {status.data?.gpu.ready ? "Prêt" : "Indisponible"}</p>
        {Object.entries(status.data?.gpu.models || {}).map(([name, value]) => (
          <p key={name}>
            <strong>{name}</strong> : {value}
          </p>
        ))}
        {Object.entries(status.data?.gpu.metrics || {}).map(([name, value]) => (
          <p key={name}>
            {name} : {value}
          </p>
        ))}
        <p>{status.data?.gpu.detail}</p>
        {status.data?.gpu.classification && (
          <p>
            Classification :{" "}
            {status.data.gpu.classification.provider === "disabled"
              ? "désactivée"
              : status.data.gpu.classification.available
                ? "disponible"
                : "indisponible · texte brut conservé"}{" "}
            · {status.data.gpu.classification.configured_model} ·{" "}
            {status.data.gpu.classification.accepted} réponses acceptées ·{" "}
            {status.data.gpu.classification.fallbacks} replis
          </p>
        )}
        {status.data?.privacy && (
          <p>
            Commandes de confidentialité en attente :{" "}
            {status.data.privacy.pending_worker_commands}
            {status.data.privacy.failure && ` · ${status.data.privacy.failure}`}
          </p>
        )}
        {Object.entries(status.data?.gpu.classification?.services || {}).map(
          ([name, service]) => (
            <p key={name}>
              {name === "correction"
                ? "Correction des transcriptions"
                : "Tri des répliques"}{" "}
              :{" "}
              {service.available ? "disponible" : "indisponible ou non vérifié"}
            </p>
          ),
        )}
      </section>
    </>
  );
}

createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={queryClient}>
    <App />
  </QueryClientProvider>,
);

function CorrectionDialog({
  u,
  session,
  action,
  onClose,
}: {
  u: Utterance;
  session: Session;
  action: Action;
  onClose: () => void;
}) {
  return (
    <Dialog.Root
      open={!!u}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className="dialog-overlay" />
        <Dialog.Content className="dialog-content">
          <Dialog.Title>Corriger la réplique</Dialog.Title>
          <Dialog.Description>
            La correction humaine sera conservée face aux révisions
            automatiques.
          </Dialog.Description>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              const f = new FormData(e.currentTarget);
              action(async () => {
                await api(
                  `/sessions/${session.id}/utterances/${u.utterance_id}`,
                  "PATCH",
                  {
                    expected_revision: u.revision,
                    text: f.get("text"),
                    person_id: f.get("person") || null,
                    character_id: f.get("character") || null,
                    category: f.get("category"),
                    reason: f.get("reason"),
                  },
                );
                onClose();
              });
            }}
          >
            <label>
              Texte
              <textarea
                aria-label="Texte"
                name="text"
                defaultValue={u.text}
                required
                maxLength={12000}
              />
            </label>
            <label>
              Personne physique
              <select name="person" defaultValue={u.person_id || ""}>
                <option value="">Inconnu</option>
                {session.participants.map((p) => (
                  <option key={p.person.id} value={p.person.id}>
                    {p.person.display_name}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Personnage narratif
              <select name="character" defaultValue={u.character_id || ""}>
                <option value="">Aucun</option>
                {session.characters.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Catégorie
              <select name="category" defaultValue={u.category}>
                {Object.entries(labels).map(([v, l]) => (
                  <option key={v} value={v}>
                    {l}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Motif (facultatif)
              <input name="reason" maxLength={500} />
            </label>
            <button>Enregistrer la correction</button>
            <Dialog.Close asChild>
              <button className="subtle" type="button">
                Annuler
              </button>
            </Dialog.Close>
          </form>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

function TranscriptRows({
  rows: allRows,
  session,
  action,
  copilotEnabled,
}: {
  rows: Utterance[];
  session: Session;
  action: Action;
  copilotEnabled?: boolean;
}) {
  const parent = useRef<HTMLDivElement>(null);
  const [showDiscarded, setShowDiscarded] = useState(false);
  const discardedCount = allRows.filter(isDiscarded).length;
  const rows = showDiscarded ? allRows : allRows.filter((u) => !isDiscarded(u));
  const [follow, setFollow] = useState(session.status === "LIVE");
  const [readingPage, setReadingPage] = useState<number | null>(null);
  const [editing, setEditing] = useState<Utterance | null>(null);
  const last = rows[rows.length - 1];
  useEffect(() => {
    if (follow && rows.length <= 80 && parent.current)
      parent.current.scrollTop = parent.current.scrollHeight;
  }, [follow, rows.length, last?.revision]);
  const readRows =
    readingPage !== null
      ? rows.slice(readingPage * 50, (readingPage + 1) * 50)
      : [];
  return (
    <>
      <div className="transcript-reading-controls">
        <label className="check">
          <input
            type="checkbox"
            checked={follow}
            onChange={(event) => {
              setFollow(event.target.checked);
              setReadingPage(null);
            }}
          />
          Suivre le direct
        </label>
        {discardedCount > 0 && (
          <label className="check">
            <input
              type="checkbox"
              checked={showDiscarded}
              onChange={(event) => setShowDiscarded(event.target.checked)}
            />
            Afficher les écartés ({discardedCount})
          </label>
        )}
        <button
          className="subtle"
          onClick={() => {
            setReadingPage(readingPage === null ? 0 : null);
            setFollow(false);
          }}
        >
          {readingPage === null
            ? "Lecture par pages (accessible)"
            : "Revenir au défilement"}
        </button>
      </div>
      {readingPage !== null ? (
        <>
          <p>
            Page {readingPage + 1} sur{" "}
            {Math.max(1, Math.ceil(rows.length / 50))}
          </p>
          <button
            disabled={readingPage === 0}
            onClick={() => setReadingPage(readingPage - 1)}
          >
            Page précédente
          </button>
          <button
            disabled={(readingPage + 1) * 50 >= rows.length}
            onClick={() => setReadingPage(readingPage + 1)}
          >
            Page suivante
          </button>
          <div>
            {readRows.map((row) => (
              <UtteranceRow
                key={row.utterance_id}
                u={row}
                session={session}
                action={action}
                onEdit={setEditing}
                copilotEnabled={copilotEnabled}
              />
            ))}
          </div>
        </>
      ) : rows.length > 80 ? (
        <Suspense fallback={<p role="status">Ouverture de la chronique…</p>}>
          <VirtualChronicle
            rows={rows}
            follow={follow}
            onPause={() => setFollow(false)}
            renderRow={(row) => (
              <UtteranceRow
                u={row}
                session={session}
                action={action}
                onEdit={setEditing}
                copilotEnabled={copilotEnabled}
              />
            )}
          />
        </Suspense>
      ) : (
        <div
          ref={parent}
          className="transcript-scroll"
          tabIndex={0}
          role="log"
          aria-label="Répliques de la chronique"
          aria-live={follow ? "polite" : "off"}
          onScroll={() => {
            const element = parent.current;
            if (
              element &&
              element.scrollHeight - element.scrollTop - element.clientHeight >
                200
            )
              setFollow(false);
          }}
        >
          {rows.map((row) => (
            <UtteranceRow
              key={row.utterance_id}
              u={row}
              session={session}
              action={action}
              onEdit={setEditing}
              copilotEnabled={copilotEnabled}
            />
          ))}
        </div>
      )}
      {editing && (
        <CorrectionDialog
          u={editing}
          session={session}
          action={action}
          onClose={() => setEditing(null)}
        />
      )}
    </>
  );
}
