import { useEffect, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, type Me, type Session } from "./api";
import { usePlugins, type WorkspaceArea } from "./Plugins";

export function Icon({ name, size = 20 }: { name: string; size?: number }) {
  const paths: Record<string, string> = {
    book: "M4 4h6l2 2 2-2h6v15h-6l-2 2-2-2H4V4Zm8 2v15",
    compass: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Zm4 5-2 6-6 2 2-6 6-2Z",
    voice:
      "M9 5a3 3 0 0 1 6 0v7a3 3 0 0 1-6 0V5Zm-3 6v1a6 6 0 0 0 12 0v-1m-6 7v4m-3 0h6",
    settings: "M4 6h16M4 12h16M4 18h16M8 3v6m8 0v6m-6 0v6",
    sword: "m5 3 14 14-2 2L3 5V3h2Zm9 15 4-4m-9 1-6 6m3-9 6 6m6-9 3-6h-3l-3 3",
    message: "M4 4h16v12H9l-5 4V4Zm4 5h8m-8 3h5",
    people:
      "M9 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8Zm-7 9v-2a7 7 0 0 1 14 0v2m1-17a4 4 0 0 1 0 8m2 3a6 6 0 0 1 3 5",
    shield: "m12 3 8 3v6c0 5-8 9-8 9s-8-4-8-9V6l8-3Zm-3 9 2 2 4-4",
    arrow: "M4 12h15m-6-6 6 6-6 6",
    plus: "M12 4v16M4 12h16",
    exit: "M9 4H4v16h5m5-4 4-4-4-4m-6 4h13",
  };
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d={paths[name] || paths.book} />
    </svg>
  );
}

export function RpgShell({
  me,
  path,
  navigate,
  logout,
  children,
}: {
  me?: Me;
  path: string;
  navigate: (path: string) => void;
  logout: () => void;
  children: ReactNode;
}) {
  const link = (href: string, text: string, icon: string, active: boolean) => (
    <a
      href={href}
      className={active ? "rail-link active" : "rail-link"}
      aria-current={active ? "page" : undefined}
      onClick={(e) => {
        if (!e.ctrlKey && !e.metaKey && e.button === 0) {
          e.preventDefault();
          navigate(href);
        }
      }}
    >
      <Icon name={icon} />
      <span>{text}</span>
      {active && <span className="nav-mark" />}
    </a>
  );
  return (
    <div className="rpg-app">
      <a className="skip-link" href="#main-content">
        Aller au contenu
      </a>
      <aside className="app-rail" aria-label="Navigation principale">
        <a
          href="/"
          className="brand"
          onClick={(e) => {
            e.preventDefault();
            navigate("/");
          }}
        >
          <span className="brand-seal">
            <Icon name="compass" size={28} />
          </span>
          <span>
            DungeonBot<small>La mémoire de votre table</small>
          </span>
        </a>
        <div className="rail-caption">Votre espace</div>
        <nav className="rail-nav">
          {link(
            "/",
            "Mes campagnes",
            "book",
            path === "/" || path.startsWith("/campaigns/"),
          )}
          {path.startsWith("/sessions/") &&
            link(path, "Partie en cours", "compass", true)}
          {me &&
            link(
              "/profile",
              "Ma voix & mes données",
              "voice",
              path.startsWith("/profile"),
            )}
          {me?.is_admin &&
            link("/admin", "État des services", "settings", path === "/admin")}
        </nav>
        <div className="rail-note">
          <Icon name="shield" />
          <p>
            Votre histoire.
            <br />
            <strong>Votre table.</strong>
          </p>
          <span>Un espace pour vivre l’aventure et en garder le fil.</span>
        </div>
        {me && (
          <div className="rail-account">
            <span className="avatar">{me.person.display_name.slice(0, 1)}</span>
            <div>
              <strong>{me.person.display_name}</strong>
              <small>
                {me.user_id ? "Espace personnel" : "Invité de la table"}
              </small>
            </div>
            <button
              className="icon-button subtle"
              aria-label="Déconnexion"
              title="Déconnexion"
              onClick={logout}
            >
              <Icon name="exit" size={18} />
            </button>
          </div>
        )}
      </aside>
      <div className="app-body">
        <header className="app-topbar">
          <span>
            <Icon name="compass" size={16} />{" "}
            {path.startsWith("/sessions/")
              ? "La table de jeu"
              : path.startsWith("/profile")
                ? "Votre profil"
                : path.startsWith("/campaigns/")
                  ? "Votre campagne"
                  : "Le carnet d’aventures"}
          </span>
          <span className="topbar-note">Chaque voix fait l’histoire.</span>
          <span className="mobile-brand">DungeonBot</span>
          {me && (
            <button
              className="mobile-logout icon-button subtle"
              aria-label="Déconnexion"
              onClick={logout}
            >
              <Icon name="exit" size={17} />
            </button>
          )}
        </header>
        <main id="main-content">{children}</main>
        <footer className="app-footer">
          <span>DungeonBot</span> Des voix, des dés, des histoires.
        </footer>
      </div>
    </div>
  );
}

const areas: {
  id: WorkspaceArea;
  name: string;
  icon: string;
  plugin?: string;
  md?: boolean;
}[] = [
  { id: "play", name: "En partie", icon: "compass" },
  {
    id: "assistant",
    name: "Assistant",
    icon: "shield",
    plugin: "gm-assistant",
  },
  { id: "story", name: "Scénario", icon: "book", plugin: "scenario", md: true },
  { id: "combat", name: "Combat", icon: "sword", plugin: "initiative" },
  {
    id: "messages",
    name: "Messages privés",
    icon: "message",
    plugin: "private-messages",
  },
  {
    id: "characters",
    name: "Fiches",
    icon: "people",
    plugin: "character-sheets",
  },
  { id: "settings", name: "La table", icon: "settings" },
];
export function SessionTabs({
  session,
  value,
  onChange,
}: {
  session: Session;
  value: WorkspaceArea;
  onChange: (area: WorkspaceArea) => void;
}) {
  const plugins = usePlugins(session.id);
  const visible = areas.filter(
    (a) =>
      (!a.md || session.can_manage) &&
      (!a.plugin ||
        plugins.data?.items.some((p) => p.id === a.plugin && p.enabled)),
  );
  useEffect(() => {
    if (plugins.data && !visible.some((a) => a.id === value)) onChange("play");
  }, [plugins.data, value, onChange]);
  return (
    <nav className="session-tabs" aria-label="Espaces de la partie">
      {visible.map((a) => (
        <button
          key={a.id}
          className={a.id === value ? "selected" : ""}
          aria-current={a.id === value ? "page" : undefined}
          onClick={() => onChange(a.id)}
        >
          <Icon name={a.icon} size={18} />
          {a.id === "assistant" && !session.can_manage ? "Mémoire" : a.name}
          {a.md && <span className="md-tag">MD</span>}
        </button>
      ))}
    </nav>
  );
}

type ScenePreview = {
  scenario: { title: string } | null;
  current_scene?: { title: string; details?: string };
  upcoming: { id: string; title: string; kind: string }[];
};
export function TableOverview({
  session,
  onChange,
}: {
  session: Session;
  onChange: (area: WorkspaceArea) => void;
}) {
  const plugins = usePlugins(session.id);
  const hasScenario =
    session.can_manage &&
    !!plugins.data?.items.some((p) => p.id === "scenario" && p.enabled);
  const context = useQuery({
    queryKey: ["scenario", session.id, ""],
    queryFn: () => api<ScenePreview>(`/sessions/${session.id}/scenario`),
    enabled: hasScenario,
    refetchInterval: 5000,
  });
  return (
    <>
      {hasScenario && (
        <section className="panel scene-preview">
          <div className="section-label">
            <Icon name="book" size={16} /> L’écran du MD{" "}
            <span className="private-label">Privé</span>
          </div>
          <h2>
            {context.data?.current_scene?.title ||
              "Préparez la prochaine scène"}
          </h2>
          <p>
            {context.data?.current_scene?.details ||
              "Ajoutez votre scénario et vos notes pour retrouver les détails utiles pendant la partie."}
          </p>
          {context.data?.upcoming?.slice(0, 1).map((item) => (
            <div className="upcoming-line" key={item.id}>
              <span className="tiny-diamond">◇</span>
              <div>
                <small>
                  {
                    {
                      test: "Test à prévoir",
                      event: "Événement",
                      encounter: "Rencontre",
                    }[item.kind]
                  }
                </small>
                <strong>{item.title}</strong>
              </div>
            </div>
          ))}
          <button className="text-button" onClick={() => onChange("story")}>
            Ouvrir le scénario <Icon name="arrow" size={16} />
          </button>
        </section>
      )}
    </>
  );
}

export function ParticipantsPreview({
  session,
  onChange,
}: {
  session: Session;
  onChange: (area: WorkspaceArea) => void;
}) {
  return (
    <section className="panel table-preview">
      <div className="section-label">
        <Icon name="people" size={16} /> Autour de la table
      </div>
      <div className="table-portraits">
        {session.participants.map((p) => (
          <div
            key={p.participant_id}
            title={p.character_name || p.person.display_name}
          >
            <span className="avatar">{p.person.display_name.slice(0, 1)}</span>
            <strong>{p.person.display_name}</strong>
            <small>
              {p.roles.includes("gm")
                ? "Maître de jeu"
                : p.character_name || "Joueur"}
            </small>
          </div>
        ))}
      </div>
      <button className="text-button" onClick={() => onChange("settings")}>
        Gérer la table <Icon name="arrow" size={16} />
      </button>
    </section>
  );
}
