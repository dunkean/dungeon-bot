// Lobby screen: an IRC-like chat. Members on the right, messages in the centre (the only thing that
// scrolls), the text field at the bottom. The lobby admin also gets the raw / corrected transcription.
import {
  lazy,
  Suspense,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type FormEvent,
} from "react";
import { flushSync } from "react-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import * as Dialog from "@radix-ui/react-dialog";
import { api, type Session, type Utterance } from "./api";
import type { Seat } from "./TableSeats";
import {
  STOP_CONFIRM,
  TableJoin,
  tableLinkKey,
  voiceDeclinedKey,
  VoiceOnboarding,
} from "./TableJoin";
import { VoiceQuestion } from "./VoiceQuestion";
import { AndroidInstall } from "./AndroidInstall";
import { isDiscarded } from "./tableTypes";
import {
  citationTitles,
  classifyMessage,
  clockTime,
  CLIENT_ICON,
  commandHints,
  connectionBadges,
  contextLabel,
  gameTone,
  newestLine,
  initRows,
  insertMention,
  keepPicks,
  leadMentions,
  isNearBottom,
  managesAsPlayer,
  MIC_BADGE,
  mentionNames,
  mergeMessages,
  nameHue,
  newClientId,
  offsetClock,
  parseSaves,
  saveRows,
  rollTotal,
  SAVE_KEYS,
  SAVE_LABELS,
  signed,
  type ChatPage,
  type ChatState,
  type Member,
  type Message,
  type Npc,
  type Roster,
  type SaveKey,
  type Stream,
} from "./lobbyChatLogic";

const PLAYER_VIEW_KEY = "dungeonbot.player-view";
// Table tests: the lobby is the whole product, so nothing on this screen leads out of it.
const LOBBY_ONLY: boolean = true;
import "./lobbyChat.css";

const QRCodeSVG = lazy(() =>
  import("qrcode.react").then((module) => ({ default: module.QRCodeSVG })),
);

const STATUS: Record<string, string> = {
  DRAFT: "En préparation",
  READY: "Prête",
  LIVE: "En direct",
  PAUSED: "En pause",
  STOPPING: "Arrêt en cours…",
  ENDED: "Arrêtée",
};
type Tab = "chat" | "raw" | "clean" | "recap";

/* ---------- data ---------- */

function useRoster(sessionId: string, personId: string) {
  return useQuery({
    queryKey: ["roster", sessionId, personId],
    queryFn: () => api<Roster>(`/sessions/${sessionId}/roster`),
    refetchInterval: 6000, // fallback: the events socket invalidates it on "roster.changed"
  });
}

function useChat(sessionId: string, personId: string) {
  const client = useQueryClient();
  const key = ["chat", sessionId, personId];
  const query = useQuery<ChatState>({
    queryKey: key,
    queryFn: async () => {
      const previous = client.getQueryData<ChatState>(key);
      const path = previous?.cursor
        ? `/sessions/${sessionId}/chat?after=${encodeURIComponent(previous.cursor)}&limit=200`
        : `/sessions/${sessionId}/chat?limit=200`;
      const page = await api<ChatPage>(path);
      return {
        messages: mergeMessages(previous?.messages ?? [], page.messages),
        cursor: page.cursor ?? previous?.cursor ?? null,
      };
    },
    refetchInterval: 4000, // fallback: the events socket invalidates it on "chat.message"
  });
  async function send(body: string, clientId: string) {
    const reply = await api<{ messages: Message[] }>(
      `/sessions/${sessionId}/chat`,
      "POST",
      {
        client_id: clientId,
        body,
      },
    );
    client.setQueryData<ChatState>(key, (previous) => ({
      messages: mergeMessages(previous?.messages ?? [], reply.messages),
      cursor: previous?.cursor ?? null,
    }));
  }
  return {
    messages: query.data?.messages ?? [],
    loading: query.isPending,
    failed: query.isError,
    send,
  };
}

/* ---------- layout helpers ---------- */

/** The visible area: it shrinks above the on-screen keyboard so the text field stays in view. */
function useVisibleArea() {
  const read = () => ({
    height: window.visualViewport?.height ?? window.innerHeight,
    top: window.visualViewport?.offsetTop ?? 0,
  });
  const [area, setArea] = useState(read);
  useEffect(() => {
    const update = () => {
      setArea(read());
      if (window.scrollY) window.scrollTo(0, 0);
    };
    const viewport = window.visualViewport;
    viewport?.addEventListener("resize", update);
    viewport?.addEventListener("scroll", update);
    window.addEventListener("resize", update);
    document.documentElement.classList.add("lobby-chat-open");
    return () => {
      viewport?.removeEventListener("resize", update);
      viewport?.removeEventListener("scroll", update);
      window.removeEventListener("resize", update);
      document.documentElement.classList.remove("lobby-chat-open");
    };
  }, []);
  return area;
}

function useMedia(query: string) {
  const [matches, setMatches] = useState(
    () => window.matchMedia(query).matches,
  );
  useEffect(() => {
    const list = window.matchMedia(query);
    const update = () => setMatches(list.matches);
    update();
    list.addEventListener("change", update);
    return () => list.removeEventListener("change", update);
  }, [query]);
  return matches;
}

/** A scrolling list glued to its bottom unless the user scrolled up. */
function useStickyScroll(newest: string | number, active = true) {
  const ref = useRef<HTMLDivElement | null>(null);
  const stuck = useRef(true);
  const [behind, setBehind] = useState(false);
  const toBottom = () => {
    const el = ref.current;
    if (el) el.scrollTop = el.scrollHeight;
    stuck.current = true;
    setBehind(false);
  };
  useLayoutEffect(() => {
    if (!active) return;
    if (stuck.current) {
      const el = ref.current;
      if (el) el.scrollTop = el.scrollHeight;
    } else setBehind(true);
  }, [newest]);
  useLayoutEffect(() => {
    // The list was hidden (another tab) and is back: start from the latest line.
    if (active) toBottom();
  }, [active]);
  useEffect(() => {
    const el = ref.current;
    if (!active || !el || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      if (stuck.current) el.scrollTop = el.scrollHeight;
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [active]);
  function onScroll() {
    const el = ref.current;
    if (!el) return;
    stuck.current = isNearBottom(el);
    if (stuck.current) setBehind(false);
  }
  return { ref, onScroll, behind, toBottom };
}

/* ---------- messages ---------- */

function MessageLine({
  message,
  selfId,
}: {
  message: Message;
  selfId: string;
}) {
  const view = classifyMessage(message, selfId);
  const time = <time>{clockTime(message.created_at)}</time>;
  const name = message.sender_name || "?";
  const colour = { "--hue": nameHue(name) } as CSSProperties;
  const who = (
    <b className="lc-name" style={colour}>
      {name}
    </b>
  );
  switch (view.kind) {
    case "system":
      return (
        <div className="lc-msg system">
          {time}
          <span className="lc-body">{message.body}</span>
        </div>
      );
    case "me":
      return (
        <div className={"lc-msg me" + (view.mine ? " mine" : "")}>
          {time}
          <span className="lc-body">
            * {who} {message.body}
          </span>
        </div>
      );
    case "whisper":
      return (
        <div className={"lc-msg whisper" + (view.mine ? " mine" : "")}>
          {time}
          <span className="lc-body">
            {who} <span className="lc-to">→ {view.to.join(", ")}</span>{" "}
            {message.body}
          </span>
        </div>
      );
    case "roll": {
      const total = rollTotal(message);
      return (
        <div className="lc-msg card roll">
          <span className="lc-icon" aria-hidden="true">
            🎲
          </span>
          <span className="lc-body">
            {who} {message.body}
            {total !== null && <strong className="lc-total"> = {total}</strong>}
          </span>
        </div>
      );
    }
    case "init": {
      const rows = initRows(message.data);
      return (
        <div className="lc-msg card init">
          <span className="lc-icon" aria-hidden="true">
            ⚔
          </span>
          <div className="lc-body">
            <div>
              Initiative <span className="lc-by">lancée par {name}</span>
            </div>
            {rows.length ? (
              <ol className="lc-order">
                {rows.map((row, index) => (
                  <li key={index} className={row.npc ? "npc" : ""}>
                    <span className="lc-total">{row.total}</span>
                    <span className="lc-who">{row.name}</span>
                    <span className="lc-calc">
                      {row.roll}
                      {row.bonus >= 0 ? "+" : "−"}
                      {Math.abs(row.bonus)}
                    </span>
                  </li>
                ))}
              </ol>
            ) : (
              <div className="lc-text">{message.body}</div>
            )}
          </div>
        </div>
      );
    }
    case "save": {
      const rows = saveRows(message.data);
      const dc = typeof message.data.dc === "number" ? message.data.dc : null;
      const label =
        typeof message.data.label === "string" ? message.data.label : "";
      return (
        <div className="lc-msg card save">
          <span className="lc-icon" aria-hidden="true">
            🔒
          </span>
          <div className="lc-body">
            <div>
              <strong className="lc-secret">Secret</strong> Jet de sauvegarde{" "}
              {label}
              {dc !== null ? ` · DD ${dc}` : ""}{" "}
              <span className="lc-by">MJ et organisateurs seulement</span>
            </div>
            {rows.length ? (
              <ol className="lc-order">
                {rows.map((row, index) => (
                  <li key={index}>
                    <span className="lc-who">{row.name}</span>
                    <strong className="lc-total">{row.total}</strong>
                    <span className="lc-calc">
                      d20 {row.roll} {row.bonus >= 0 ? "+" : "−"}{" "}
                      {Math.abs(row.bonus)}
                      {row.missing_bonus ? " · bonus non renseigné" : ""}
                    </span>
                    {row.passed !== null && (
                      <span>{row.passed ? "✓ réussi" : "✗ raté"}</span>
                    )}
                  </li>
                ))}
              </ol>
            ) : (
              <div className="lc-text">{message.body}</div>
            )}
          </div>
        </div>
      );
    }
    case "rule_question":
      return (
        <div className="lc-msg card question">
          <span className="lc-icon" aria-hidden="true">
            ?
          </span>
          <span className="lc-body">
            {/* Heard at the table from an unknown voice: no asker to show. */}
            {message.sender_name ? who : null}{" "}
            <span className="lc-text">{message.body}</span>
          </span>
        </div>
      );
    case "rule_answer": {
      const asker =
        typeof message.data.asker === "string" ? message.data.asker : "";
      const sources = citationTitles(message.data);
      const read = contextLabel(message.data);
      return (
        <div className="lc-msg card answer">
          <span className="lc-icon" aria-hidden="true">
            📖
          </span>
          <div className="lc-body">
            <div className="lc-by">
              {read ? "Relecture" : "Règle"}
              {asker ? ` · pour ${asker}` : ""}
              {read ? ` · ${read}` : ""}
            </div>
            <div className="lc-text">{message.body}</div>
            {sources.length > 0 && (
              <div className="lc-by">Sources : {sources.join(" · ")}</div>
            )}
          </div>
        </div>
      );
    }
    default:
      return (
        <div className={"lc-msg say" + (view.mine ? " mine" : "")}>
          {time}
          <span className="lc-body">
            {who} <span className="lc-text">{message.body}</span>
          </span>
        </div>
      );
  }
}

/* ---------- members ---------- */

const LONG_PRESS_MS = 500;

function MembersPanel({
  members,
  selfId,
  onPick,
  onEditSelf,
  onViewSheet,
  onCut,
}: {
  members: Member[];
  selfId: string;
  onPick: (member: Member) => void;
  onEditSelf: (member: Member) => void;
  /** GM and lobby manager only: long press (right click on PC) opens someone's sheet. */
  onViewSheet?: (member: Member) => void;
  /** Lobby manager only: stops or restores a stream on the server, the phone keeps its microphone. */
  onCut?: (stream: Stream) => void;
}) {
  const press = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pressed = useRef(false); // the long press fired: swallow the click that follows
  const cancelPress = () => {
    if (press.current) clearTimeout(press.current);
    press.current = null;
  };
  useEffect(() => cancelPress, []);
  const startPress = (member: Member) => {
    pressed.current = false;
    if (!onViewSheet) return;
    cancelPress();
    press.current = setTimeout(() => {
      pressed.current = true;
      onViewSheet(member);
    }, LONG_PRESS_MS);
  };
  const sorted = [...members].sort(
    (a, b) =>
      Number(b.role === "gm") - Number(a.role === "gm") ||
      Number(b.online) - Number(a.online) ||
      a.player.localeCompare(b.player, "fr"),
  );
  if (!sorted.length) return <p className="lc-empty">Personne encore.</p>;
  return (
    <ul className="lc-members-list">
      {sorted.map((member) => {
        const own = !!member.person_id && member.person_id === selfId;
        const here = !!member.person_id;
        return (
          <li key={member.seat_id}>
            <button
              type="button"
              className={
                "lc-member" +
                (own ? " own" : "") +
                (member.online ? "" : " away")
              }
              disabled={!here}
              onPointerDown={() => !own && startPress(member)}
              onPointerUp={cancelPress}
              onPointerLeave={cancelPress}
              onPointerCancel={cancelPress}
              onContextMenu={(event) => {
                if (own || !onViewSheet) return;
                event.preventDefault();
                cancelPress();
                pressed.current = true;
                onViewSheet(member);
              }}
              onClick={() => {
                if (pressed.current) {
                  pressed.current = false;
                  return;
                }
                if (own) onEditSelf(member);
                else onPick(member);
              }}
              title={
                own
                  ? "Modifier mon personnage"
                  : here
                    ? `Écrire à ${member.player} (message privé)`
                    : "Pas encore arrivé"
              }
            >
              <span
                className={"lc-dot " + (member.online ? "on" : "off")}
                aria-label={member.online ? "en ligne" : "hors ligne"}
              />
              <span className="lc-member-text">
                <span className="lc-member-name">
                  {member.player}
                  {member.role === "gm" && <em className="lc-gm">MJ</em>}
                  {member.is_manager && <em className="lc-gm">Admin</em>}
                  {own && <small> (vous)</small>}
                  {connectionBadges(member).map((badge) => (
                    <span
                      key={badge.icon}
                      className="lc-client"
                      title={badge.title}
                      aria-label={badge.title}
                    >
                      {badge.icon}
                    </span>
                  ))}
                </span>
                {member.character && (
                  <span className="lc-member-char">{member.character}</span>
                )}
              </span>
              <span className="lc-member-state">
                {here && (
                  <span
                    className={
                      "lc-voice-badge" + (member.voice_ready ? " ok" : "")
                    }
                    title={
                      member.voice_ready
                        ? "Empreinte vocale enregistrée"
                        : "Pas d’empreinte vocale : sa voix ira à d’autres joueurs"
                    }
                  >
                    {member.voice_ready ? "voix ✓" : "sans voix"}
                  </span>
                )}
                {here && (
                  <span
                    className={"lc-mic-badge " + member.mic}
                    title={MIC_BADGE[member.mic][1]}
                  >
                    {MIC_BADGE[member.mic][0]}
                  </span>
                )}
              </span>
            </button>
            {onCut && member.streams.length > 0 && (
              <div className="lc-member-cuts">
                {member.streams.map((stream) => (
                  <button
                    key={stream.device_id}
                    type="button"
                    className={stream.state === "cut" ? "restore" : ""}
                    title={
                      stream.state === "cut"
                        ? "Rétablir ce flux"
                        : "Couper ce flux sur le serveur (le micro du téléphone reste ouvert)"
                    }
                    onClick={() => onCut(stream)}
                  >
                    {stream.state === "cut" ? "Rétablir" : "Couper"}{" "}
                    {CLIENT_ICON[stream.client]}
                  </button>
                ))}
              </div>
            )}
          </li>
        );
      })}
    </ul>
  );
}

function MemberSheet({
  member,
  onClose,
}: {
  member: Member;
  onClose: () => void;
}) {
  return (
    <Dialog.Root open onOpenChange={(open) => !open && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="lc-overlay" />
        <Dialog.Content className="lc-dialog" aria-describedby={undefined}>
          <Dialog.Title>{member.player}</Dialog.Title>
          {member.character && <p className="lc-by">{member.character}</p>}
          <p>Initiative {signed(member.initiative_bonus)}</p>
          {member.saves ? (
            <dl className="lc-saves">
              {SAVE_KEYS.map((key) => (
                <div key={key}>
                  <dt>{SAVE_LABELS[key]}</dt>
                  <dd>{signed(member.saves?.[key] ?? 0)}</dd>
                </div>
              ))}
            </dl>
          ) : (
            <p className="lc-empty">Jets de sauvegarde non renseignés.</p>
          )}
          {member.npcs.length > 0 && (
            <>
              <h3 className="lc-pane-title">PNJ</h3>
              <ul className="lc-sheet-npcs">
                {member.npcs.map((npc) => (
                  <li key={npc.id ?? npc.name}>
                    {npc.name} ({signed(npc.initiative_bonus)})
                  </li>
                ))}
              </ul>
            </>
          )}
          <div className="lc-dialog-actions">
            <button type="button" className="lc-btn ghost" onClick={onClose}>
              Fermer
            </button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

type NpcDraft = { id?: string; name: string; bonus: string };

function MemberEditor({
  sessionId,
  member,
  onClose,
}: {
  sessionId: string;
  member: Member;
  onClose: () => void;
}) {
  const client = useQueryClient();
  const [character, setCharacter] = useState(member.character || "");
  const [bonus, setBonus] = useState(String(member.initiative_bonus));
  const [npcs, setNpcs] = useState<NpcDraft[]>(
    member.npcs.map((npc) => ({
      id: npc.id,
      name: npc.name,
      bonus: String(npc.initiative_bonus),
    })),
  );
  const [saves, setSaves] = useState(
    () =>
      Object.fromEntries(
        SAVE_KEYS.map((key) => [key, String(member.saves?.[key] ?? 0)]),
      ) as Record<SaveKey, string>,
  );
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const canNpc = member.role === "gm" || member.is_manager;

  async function save(event: FormEvent) {
    event.preventDefault();
    const parsed = Number.parseInt(bonus, 10);
    if (!Number.isFinite(parsed))
      return setError("Le bonus d’initiative doit être un nombre.");
    const parsedSaves = parseSaves(saves);
    if (!parsedSaves)
      return setError("Les jets de sauvegarde doivent être des nombres.");
    const cleaned: Npc[] = [];
    for (const npc of npcs) {
      if (!npc.name.trim()) continue;
      const value = Number.parseInt(npc.bonus, 10);
      if (!Number.isFinite(value))
        return setError(`Bonus invalide pour « ${npc.name} ».`);
      cleaned.push({
        ...(npc.id ? { id: npc.id } : {}),
        name: npc.name.trim(),
        initiative_bonus: value,
      });
    }
    setBusy(true);
    setError("");
    try {
      await api<Member>(
        `/sessions/${sessionId}/roster/${member.seat_id}`,
        "PATCH",
        {
          character: character.trim() || null,
          initiative_bonus: parsed,
          saves: parsedSaves,
          ...(canNpc ? { npcs: cleaned } : {}),
        },
      );
      await client.invalidateQueries({ queryKey: ["roster", sessionId] });
      onClose();
    } catch (failure) {
      setError((failure as Error).message);
      setBusy(false);
    }
  }

  return (
    <Dialog.Root open onOpenChange={(open) => !open && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="lc-overlay" />
        <Dialog.Content className="lc-dialog" aria-describedby={undefined}>
          <Dialog.Title>{member.player}</Dialog.Title>
          <form onSubmit={save}>
            <label>
              Personnage
              <input
                value={character}
                maxLength={100}
                onChange={(e) => setCharacter(e.target.value)}
              />
            </label>
            <label>
              Bonus d’initiative
              <input
                type="number"
                inputMode="numeric"
                step={1}
                value={bonus}
                onChange={(e) => setBonus(e.target.value)}
              />
            </label>
            <fieldset className="lc-saves-edit">
              <legend>Jets de sauvegarde (bonus)</legend>
              {SAVE_KEYS.map((key) => (
                <label key={key}>
                  {SAVE_LABELS[key]}
                  <input
                    type="number"
                    inputMode="numeric"
                    step={1}
                    value={saves[key]}
                    onChange={(e) =>
                      setSaves({ ...saves, [key]: e.target.value })
                    }
                  />
                </label>
              ))}
            </fieldset>
            {canNpc && (
              <fieldset className="lc-npcs">
                <legend>PNJ</legend>
                {npcs.map((npc, index) => (
                  <div className="lc-npc" key={npc.id ?? `new-${index}`}>
                    <input
                      aria-label="Nom du PNJ"
                      placeholder="Nom"
                      value={npc.name}
                      maxLength={100}
                      onChange={(e) =>
                        setNpcs(
                          npcs.map((n, i) =>
                            i === index ? { ...n, name: e.target.value } : n,
                          ),
                        )
                      }
                    />
                    <input
                      aria-label="Bonus d’initiative du PNJ"
                      type="number"
                      inputMode="numeric"
                      step={1}
                      value={npc.bonus}
                      onChange={(e) =>
                        setNpcs(
                          npcs.map((n, i) =>
                            i === index ? { ...n, bonus: e.target.value } : n,
                          ),
                        )
                      }
                    />
                    <button
                      type="button"
                      className="lc-btn ghost"
                      aria-label={`Retirer ${npc.name || "ce PNJ"}`}
                      onClick={() =>
                        setNpcs(npcs.filter((_, i) => i !== index))
                      }
                    >
                      ×
                    </button>
                  </div>
                ))}
                <button
                  type="button"
                  className="lc-btn ghost"
                  onClick={() => setNpcs([...npcs, { name: "", bonus: "0" }])}
                >
                  + PNJ
                </button>
              </fieldset>
            )}
            {error && (
              <p className="lc-error" role="alert">
                {error}
              </p>
            )}
            <div className="lc-dialog-actions">
              <button type="submit" className="lc-btn primary" disabled={busy}>
                Enregistrer
              </button>
              <button type="button" className="lc-btn ghost" onClick={onClose}>
                Annuler
              </button>
            </div>
          </form>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

/* ---------- transcription panes (admin) ---------- */

type Recap = {
  status: string;
  summary?: { id: string; text: string }[];
};

/** The session summary, the same one the assistant keeps: extracts of the transcript, no paid model. */
function RecapPane({ sessionId }: { sessionId: string }) {
  const client = useQueryClient();
  const key = ["lobby-recap", sessionId];
  const state = useQuery({
    queryKey: key,
    queryFn: () =>
      api<{ recap: Recap | null }>(`/sessions/${sessionId}/copilot`),
  });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function generate() {
    setBusy(true);
    setError("");
    try {
      await api(`/sessions/${sessionId}/copilot/recap`, "POST");
      await client.invalidateQueries({ queryKey: key });
    } catch (failure) {
      setError((failure as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const recap = state.data?.recap;
  const lines = recap?.summary ?? [];
  return (
    <section className="lc-pane" aria-label="Résumé">
      <div className="lc-list">
        <button
          type="button"
          className="lc-btn"
          disabled={busy}
          onClick={() => void generate()}
        >
          {busy
            ? "Génération…"
            : recap
              ? "Refaire le résumé"
              : "Faire le résumé"}
        </button>
        {(error || state.isError) && (
          <p className="lc-error" role="alert">
            {error || "Résumé indisponible pour le moment."}
          </p>
        )}
        {recap?.status === "stale" && (
          <p className="lc-notice">
            Ce résumé n’est plus à jour : refaites-le.
          </p>
        )}
        {state.isSuccess && recap?.status !== "stale" && !lines.length && (
          <p className="lc-empty">Aucun résumé pour l’instant.</p>
        )}
        {lines.map((line) => (
          <p key={line.id} className="lc-msg say">
            <span className="lc-text">{line.text}</span>
          </p>
        ))}
      </div>
    </section>
  );
}

function TranscriptPane({
  mode,
  utterances,
  members,
}: {
  mode: "raw" | "clean";
  utterances: Utterance[];
  members: Member[];
}) {
  const names = useMemo(
    () =>
      new Map(
        members
          .filter((m) => m.person_id)
          .map((m) => [m.person_id as string, m.player]),
      ),
    [members],
  );
  // `raw_text` is the speech recognition output, `text` the cleaned / corrected line.
  const rows = useMemo(
    () =>
      (mode === "clean"
        ? utterances.filter((u) => !isDiscarded(u))
        : utterances
      ).slice(-500),
    [mode, utterances],
  );
  const sticky = useStickyScroll(newestLine(rows));
  return (
    <section
      className="lc-pane lc-transcript"
      aria-label={
        mode === "raw" ? "Transcription brute" : "Transcription corrigée"
      }
    >
      <h2 className="lc-pane-title">
        {mode === "raw" ? "Transcription brute" : "Transcription corrigée"}
      </h2>
      <div className="lc-list" ref={sticky.ref} onScroll={sticky.onScroll}>
        {rows.length === 0 && (
          <p className="lc-empty">Rien de transcrit pour l’instant.</p>
        )}
        {rows.map((row) => (
          <div
            key={row.utterance_id}
            className={
              "lc-msg say" +
              (row.status === "PARTIAL" ? " partial" : "") +
              (isDiscarded(row) ? " dim" : "") +
              (gameTone(row.category) ? " " + gameTone(row.category) : "")
            }
            title={
              gameTone(row.category) === "in-game"
                ? "En jeu"
                : gameTone(row.category) === "off-game"
                  ? "Hors jeu"
                  : undefined
            }
          >
            <time>{offsetClock(row.start_ms)}</time>
            <span className="lc-body">
              <b
                className="lc-name"
                style={
                  {
                    "--hue": nameHue(names.get(row.person_id || "") || "?"),
                  } as CSSProperties
                }
              >
                {(row.person_id && names.get(row.person_id)) || "Inconnu"}
              </b>{" "}
              <span className="lc-text">
                {mode === "raw" ? row.raw_text || row.text : row.text}
              </span>
            </span>
          </div>
        ))}
      </div>
      {sticky.behind && (
        <button type="button" className="lc-behind" onClick={sticky.toBottom}>
          ↓ Plus récent
        </button>
      )}
    </section>
  );
}

/* ---------- table link popover (admin) ---------- */

function LinkPopover({ link }: { link: string }) {
  const [copied, setCopied] = useState(false);
  async function copy() {
    try {
      await navigator.clipboard.writeText(link);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      /* clipboard unavailable: the link is displayed below */
    }
  }
  return (
    <div className="lc-popover" role="dialog" aria-label="Lien de la table">
      <Suspense fallback={<p>QR code…</p>}>
        <QRCodeSVG value={link} size={180} marginSize={2} />
      </Suspense>
      <code>{link}</code>
      <button type="button" className="lc-btn ghost" onClick={copy}>
        {copied ? "Copié" : "Copier le lien"}
      </button>
      <AndroidInstall link={link} />
    </div>
  );
}

/* ---------- the screen ---------- */

export function LobbyChat({
  session: s,
  personId,
  gpuReady,
  players,
  capture,
  micOn,
  micNeedsTap,
  muted,
  onMic,
  onMute,
  onMicStop,
  onFull,
  utterances,
}: {
  session: Session;
  personId: string;
  gpuReady: boolean;
  players: Seat[];
  capture: { status: string; level: number; warning: string | null };
  micOn: boolean;
  /** Was on before a reload, and the browser wants a gesture to open it again. */
  micNeedsTap: boolean;
  muted: boolean;
  onMic: () => Promise<void>;
  onMute: () => void;
  onMicStop: () => void;
  onFull: () => void;
  utterances: Utterance[];
}) {
  const client = useQueryClient();
  const area = useVisibleArea();
  const wide = useMedia("(min-width: 1100px)");
  const phone = useMedia("(max-width: 719px)");
  const roster = useRoster(s.id, personId);
  const chat = useChat(s.id, personId);
  const members = roster.data?.members ?? [];
  const selfId = roster.data?.me ?? personId;
  const known = useMemo(() => members.flatMap(mentionNames), [members]);
  const ownSeat = members.find(
    (m) => m.person_id === selfId && !m.seat_id.startsWith("p-"),
  );
  // Chosen per device: an organiser or a GM who plays can keep the player page on a phone and
  // their own page on a PC. It changes this screen only, never the rights of the account.
  const [wantsPlayerView, setWantsPlayerView] = useState(
    () => localStorage.getItem(PLAYER_VIEW_KEY) === "1",
  );
  const leads = s.can_manage || ownSeat?.role === "gm";
  const leadPage = s.can_manage ? "Vue organisateur" : "Vue MJ";
  const asPlayer = managesAsPlayer(leads, !!ownSeat, wantsPlayerView);
  function switchView() {
    const next = !asPlayer;
    if (next) localStorage.setItem(PLAYER_VIEW_KEY, "1");
    else localStorage.removeItem(PLAYER_VIEW_KEY);
    setWantsPlayerView(next);
  }
  const gmView =
    !asPlayer &&
    (!!roster.data?.manager ||
      members.some((m) => m.person_id === selfId && m.role === "gm"));
  // Only capture stops: the lobby stays open, and the organiser can restart it.
  const stopped = ["STOPPING", "ENDED"].includes(s.status);
  const admin = s.can_manage && !asPlayer;

  const [tab, setTab] = useState<Tab>("chat");
  const [split, setSplit] = useState(false);
  const [showMembers, setShowMembers] = useState(false);
  const [showLink, setShowLink] = useState(false);
  // "self": the lobby owner takes a seat; "other": another person joins on this device.
  const [adding, setAdding] = useState<"self" | "other" | null>(null);
  const [viewing, setViewing] = useState<Member | null>(null);
  const [leaving, setLeaving] = useState(false);
  const queries = useQueryClient();
  /** Leaves the seat but keeps the voice and the consents: the owner can sit back down. */
  async function leaveSeat(seat: Member) {
    setLeaving(true);
    try {
      await api(`/sessions/${s.id}/seats/${seat.seat_id}/leave`, "POST");
      await queries.invalidateQueries({ queryKey: ["roster", s.id] });
    } finally {
      setLeaving(false);
    }
  }
  const [editing, setEditing] = useState<Member | null>(null);
  const [text, setText] = useState("");
  const [sendError, setSendError] = useState("");
  const [sending, setSending] = useState(false);
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [link, setLink] = useState<string | null>(() => {
    const token = localStorage.getItem(tableLinkKey(s.id));
    return token ? `${location.origin}/t#${token}` : null;
  });
  const input = useRef<HTMLInputElement | null>(null);
  const pending = useRef<{ body: string; id: string } | null>(null);
  const picked = useRef<string[]>([]); // names chosen from the list, for the line being written
  const popover = useRef<HTMLDivElement | null>(null);
  const splitOn = admin && wide && split;
  const showChat = !admin || tab === "chat" || splitOn;
  const sticky = useStickyScroll(chat.messages.length, showChat);

  useEffect(() => {
    if (!s.can_manage) return;
    api<{ url: string }>(`/sessions/${s.id}/seat-link`, "POST")
      .then((reply) => setLink(reply.url))
      .catch(() => {});
  }, [s.id, s.can_manage]);

  useEffect(() => {
    if (!showLink) return;
    const close = (event: MouseEvent) => {
      if (!popover.current?.contains(event.target as Node)) setShowLink(false);
    };
    const escape = (event: KeyboardEvent) =>
      event.key === "Escape" && setShowLink(false);
    document.addEventListener("mousedown", close);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("mousedown", close);
      document.removeEventListener("keydown", escape);
    };
  }, [showLink]);

  async function run(fn: () => Promise<unknown>) {
    setBusy(true);
    setNotice("");
    try {
      await fn();
      await client.invalidateQueries({ queryKey: ["session", s.id] });
    } catch (failure) {
      setNotice((failure as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const transition = (action: string) =>
    run(() => api(`/sessions/${s.id}/${action}`, "POST"));
  const cutStream = (stream: Stream) =>
    run(async () => {
      await api(`/sessions/${s.id}/devices/${stream.device_id}/cut`, "POST", {
        cut: stream.state !== "cut",
      });
      await client.invalidateQueries({ queryKey: ["roster", s.id] });
    });
  const ownCut = members.some((m) => m.person_id === selfId && m.mic === "cut");
  const canSpeak = !!s.own_participant_id;
  // Seated people are the speakers. A lobby owner without a seat can still add a microphone: the
  // server keeps it as an extra source, attributed to nobody.
  const canRecord = canSpeak && (!!ownSeat || s.can_manage) && !stopped;
  const seatKnown = !!roster.data;
  const wasSeated = useRef(false);
  useEffect(() => {
    if (!seatKnown) return;
    // Left the table, maybe from another connection: nothing may keep recording this person.
    // Only the leaving counts for an owner, whose microphone may be running without a seat.
    if (!ownSeat && (!s.can_manage || wasSeated.current)) onMicStop();
    wasSeated.current = !!ownSeat;
  }, [seatKnown, !!ownSeat]);
  // A seated person without a voiceprint is asked on arrival, once: they may say no.
  const [voiceAnswered, setVoiceAnswered] = useState(false);
  const askVoice =
    !voiceAnswered &&
    !adding &&
    gpuReady &&
    !stopped &&
    !!ownSeat &&
    !ownSeat.voice_ready &&
    !localStorage.getItem(voiceDeclinedKey(s.id, selfId));

  async function start() {
    // One click: make this phone's microphone ready if needed, then start.
    await run(async () => {
      if (s.status === "DRAFT") await api(`/sessions/${s.id}/ready`, "POST");
      if (stopped) await api(`/sessions/${s.id}/restart`, "POST");
      if (!micOn && canSpeak && ownSeat) await onMic();
      try {
        await api(`/sessions/${s.id}/start`, "POST");
      } catch (failure) {
        if (/microphone/i.test((failure as Error).message))
          throw new Error(
            "Aucun micro actif : sur au moins un appareil, touchez le bouton micro.",
          );
        throw failure;
      }
    });
  }

  function pick(member: Member) {
    const field = input.current;
    const next = insertMention(field?.value ?? text, member.player, known);
    picked.current = [...new Set([...picked.current, member.player])];
    // Value and caret in the same task: no keystroke can land between the tag and the caret.
    flushSync(() => {
      setText(next);
      setShowMembers(false);
    });
    field?.focus();
    field?.setSelectionRange(next.length, next.length);
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    // Whatever happened in the field, a picked name still leads: a whisper cannot go public.
    const body = leadMentions(text.trim(), picked.current, known);
    if (!body || sending) return;
    if (body !== text.trim()) setText(body);
    if (!pending.current || pending.current.body !== body)
      pending.current = { body, id: newClientId() };
    setSending(true);
    setSendError("");
    try {
      await chat.send(body, pending.current.id);
      pending.current = null;
      picked.current = [];
      setText("");
      sticky.toBottom();
    } catch (failure) {
      setSendError((failure as Error).message);
    } finally {
      setSending(false);
      input.current?.focus();
    }
  }

  const hints = commandHints(text, gmView);
  const level = Math.min(1, capture.level / 0.3);
  const micState = !micOn ? "off" : muted ? "muted" : "on";
  const showRaw = admin && (tab === "raw" || splitOn);
  const showClean = admin && (tab === "clean" || splitOn);
  const tabs: [Tab, string, string][] = [
    ["chat", "Chat", "Chat"],
    ["raw", "Transcription brute", "Brute"],
    ["clean", "Transcription corrigée", "Corrigée"],
    ["recap", "Résumé", "Résumé"],
  ];

  return (
    <div
      className="lobby-chat"
      style={{ height: area.height, top: area.top } as CSSProperties}
    >
      <div className="lc-head">
        <div className="lc-title">
          <h1>{s.title}</h1>
          <span className={"lc-status " + s.status.toLowerCase()}>
            {STATUS[s.status] || s.status}
            {!gpuReady && " · calcul non connecté"}
          </span>
        </div>
        <div className="lc-head-actions">
          {admin && (
            <>
              {stopped && (
                <button
                  type="button"
                  className="lc-btn primary"
                  disabled={busy}
                  onClick={start}
                  title="Relancer la partie"
                >
                  ▶<span className="lc-long"> Relancer</span>
                </button>
              )}
              {["DRAFT", "READY"].includes(s.status) && (
                <button
                  type="button"
                  className="lc-btn primary"
                  disabled={busy || !gpuReady}
                  onClick={start}
                  title="Lancer la partie"
                >
                  ▶<span className="lc-long"> Lancer</span>
                </button>
              )}
              {s.status === "LIVE" && (
                <button
                  type="button"
                  className="lc-btn"
                  disabled={busy}
                  onClick={() => transition("pause")}
                  title="Mettre la partie en pause"
                >
                  ⏸<span className="lc-long"> Pause</span>
                </button>
              )}
              {s.status === "PAUSED" && (
                <button
                  type="button"
                  className="lc-btn primary"
                  disabled={busy || !gpuReady}
                  onClick={() => transition("resume")}
                  title="Reprendre la partie"
                >
                  ▶<span className="lc-long"> Reprendre</span>
                </button>
              )}
              {["LIVE", "PAUSED"].includes(s.status) && (
                <button
                  type="button"
                  className="lc-btn danger"
                  disabled={busy}
                  onClick={() => confirm(STOP_CONFIRM) && transition("stop")}
                  title="Arrêter la partie"
                >
                  ■<span className="lc-long"> Arrêter</span>
                </button>
              )}
              {link && (
                <div className="lc-popover-anchor" ref={popover}>
                  <button
                    type="button"
                    className="lc-btn ghost"
                    aria-expanded={showLink}
                    onClick={() => setShowLink(!showLink)}
                    title="Lien et QR code de la table"
                  >
                    🔗<span className="lc-long"> Lien</span>
                  </button>
                  {showLink && <LinkPopover link={link} />}
                </div>
              )}
              {!LOBBY_ONLY && (
                <button
                  type="button"
                  className="lc-btn ghost"
                  onClick={onFull}
                  title="Vue complète (console, réglages)"
                >
                  ⚙<span className="lc-long"> Vue complète</span>
                </button>
              )}
            </>
          )}
          {leads && ownSeat && (
            <button
              type="button"
              className="lc-btn ghost"
              onClick={switchView}
              aria-label={asPlayer ? leadPage : "Vue joueur"}
              title={
                asPlayer
                  ? `${leadPage} sur cet appareil`
                  : "Vue joueur sur cet appareil"
              }
            >
              {asPlayer ? "👑" : "🎲"}
              <span className="lc-long">
                {asPlayer ? ` ${leadPage}` : " Vue joueur"}
              </span>
            </button>
          )}
          <button
            type="button"
            className="lc-btn ghost lc-members-toggle"
            aria-expanded={showMembers}
            onClick={() => setShowMembers(!showMembers)}
            title="Membres"
          >
            👥 {members.length}
          </button>
        </div>
      </div>

      {admin && (
        <div className="lc-tabs" role="tablist" aria-label="Affichage">
          {tabs.map(([id, long, short]) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={splitOn || tab === id}
              className={"lc-tab" + (splitOn || tab === id ? " active" : "")}
              disabled={splitOn}
              onClick={() => setTab(id)}
            >
              <span className="lc-long">{long}</span>
              <span className="lc-short">{short}</span>
            </button>
          ))}
          {wide && (
            <button
              type="button"
              className={"lc-tab lc-split" + (split ? " active" : "")}
              aria-pressed={split}
              onClick={() => setSplit(!split)}
              title="Afficher le chat et les transcriptions côte à côte"
            >
              ◫ Côte à côte
            </button>
          )}
        </div>
      )}

      {notice && (
        <p className="lc-error lc-notice" role="alert">
          {notice}
        </p>
      )}

      <div className="lc-body-row">
        <div className={"lc-panes" + (splitOn ? " split" : "")}>
          {showChat && (
            <section className="lc-pane lc-chat" aria-label="Chat">
              <div
                className="lc-list"
                ref={sticky.ref}
                onScroll={sticky.onScroll}
                role="log"
                aria-live="polite"
              >
                {chat.loading && <p className="lc-empty">Ouverture du chat…</p>}
                {chat.failed && !chat.messages.length && (
                  <p className="lc-error">Chat indisponible pour le moment.</p>
                )}
                {!chat.loading &&
                  !chat.failed &&
                  chat.messages.length === 0 && (
                    <p className="lc-empty">
                      Aucun message. Écrivez ici, ou tapez <code>/help</code>.
                    </p>
                  )}
                {chat.messages.map((message) => (
                  <MessageLine
                    key={message.id}
                    message={message}
                    selfId={selfId}
                  />
                ))}
              </div>
              {sticky.behind && (
                <button
                  type="button"
                  className="lc-behind"
                  onClick={sticky.toBottom}
                >
                  ↓ Nouveaux messages
                </button>
              )}
              <div className="lc-composer">
                {hints.length > 0 && (
                  <ul className="lc-hints" aria-label="Commandes">
                    {hints.map((command) => (
                      <li key={command.name}>
                        <button
                          type="button"
                          onMouseDown={(e) => e.preventDefault()}
                          onClick={() => {
                            picked.current = [];
                            setText(command.name + " ");
                            input.current?.focus();
                          }}
                        >
                          <code>{command.usage}</code>
                          <span>{command.help}</span>
                        </button>
                      </li>
                    ))}
                  </ul>
                )}
                {(sendError || capture.warning) && (
                  <p
                    className={sendError ? "lc-error" : "lc-warning"}
                    role={sendError ? "alert" : undefined}
                  >
                    {sendError || capture.warning}
                  </p>
                )}
                {micNeedsTap && (
                  <p className="lc-notice" role="status">
                    Touchez le bouton micro pour le réactiver : la partie
                    continue.
                  </p>
                )}
                {ownCut && (
                  <p className="lc-notice" role="status">
                    L’organisateur a coupé votre flux : votre voix n’est plus
                    enregistrée.
                  </p>
                )}
                {s.status === "PAUSED" ? (
                  <p className="lc-notice" role="status">
                    Partie en pause : rien n’est enregistré.
                  </p>
                ) : stopped ? (
                  <p className="lc-notice" role="status">
                    Partie arrêtée : l’organisateur peut la relancer.
                  </p>
                ) : (
                  s.status !== "LIVE" && (
                    <p className="lc-notice" role="status">
                      {admin
                        ? "La partie n’est pas lancée : touchez « Lancer » pour démarrer l’enregistrement."
                        : "La partie n’est pas lancée : votre micro démarrera quand l’organisateur la lancera."}
                    </p>
                  )
                )}
                <form className="lc-form" onSubmit={submit}>
                  {canRecord && (
                    <button
                      type="button"
                      className={"lc-btn lc-mic " + micState}
                      style={{ "--level": level } as CSSProperties}
                      aria-pressed={micState === "on"}
                      title={
                        micNeedsTap
                          ? "Touchez pour réactiver votre micro"
                          : micState === "off"
                            ? ownSeat
                              ? "Activer mon micro"
                              : "Ajouter ce micro comme source, attribuée à personne"
                            : micState === "on"
                              ? "Micro actif : toucher pour le couper"
                              : "Micro en pause : toucher pour le reprendre"
                      }
                      aria-label={
                        micState === "off"
                          ? "Activer mon micro"
                          : micState === "on"
                            ? "Couper mon micro"
                            : "Reprendre mon micro"
                      }
                      onClick={() => {
                        if (!micOn) void run(onMic);
                        else onMute();
                      }}
                    >
                      <span aria-hidden="true">
                        {micState === "muted" ? "🔇" : "🎤"}
                      </span>
                      <span className="lc-mic-level" aria-hidden="true" />
                    </button>
                  )}
                  {canSpeak && (
                    <VoiceQuestion
                      session={s}
                      personId={personId}
                      players={players}
                      compact
                    />
                  )}
                  <input
                    ref={input}
                    value={text}
                    onChange={(e) => {
                      picked.current = keepPicks(
                        text,
                        e.target.value,
                        picked.current,
                      );
                      setText(e.target.value);
                      if (sendError) setSendError("");
                    }}
                    placeholder={
                      phone
                        ? "Message ou /commande"
                        : "Message, @nom pour un message privé, /help"
                    }
                    aria-label="Message"
                    enterKeyHint="send"
                    autoComplete="off"
                    autoCapitalize="sentences"
                  />
                  <button
                    type="submit"
                    className="lc-btn primary lc-send"
                    disabled={sending || !text.trim()}
                  >
                    <span className="lc-long">Envoyer</span>
                    <span className="lc-short" aria-hidden="true">
                      ➤
                    </span>
                  </button>
                </form>
              </div>
            </section>
          )}
          {admin && tab === "recap" && !splitOn && (
            <RecapPane sessionId={s.id} />
          )}
          {showRaw && (
            <TranscriptPane
              mode="raw"
              utterances={utterances}
              members={members}
            />
          )}
          {showClean && (
            <TranscriptPane
              mode="clean"
              utterances={utterances}
              members={members}
            />
          )}
        </div>

        <aside
          className={"lc-members" + (showMembers ? " open" : "")}
          aria-label="Membres"
        >
          <h2 className="lc-pane-title">À la table</h2>
          <MembersPanel
            members={members}
            selfId={selfId}
            onPick={pick}
            onEditSelf={setEditing}
            onViewSheet={gmView ? setViewing : undefined}
            onCut={admin ? (stream) => void cutStream(stream) : undefined}
          />
          {roster.isError && <p className="lc-error">Liste indisponible.</p>}
          {admin && link && (
            <label className="lc-play-too">
              <input
                type="checkbox"
                checked={!!ownSeat}
                disabled={leaving}
                onChange={() => {
                  if (ownSeat) void leaveSeat(ownSeat);
                  else {
                    setAdding("self");
                    setShowMembers(false);
                  }
                }}
              />
              Je joue aussi
            </label>
          )}
          {link && (
            <button
              className="lc-btn ghost lc-add-player"
              onClick={() => {
                setAdding("other");
                setShowMembers(false);
              }}
            >
              + Ajouter un joueur
            </button>
          )}
        </aside>
      </div>

      {adding && link && (
        <div
          className="lc-join"
          role="dialog"
          aria-modal="true"
          aria-label={adding === "self" ? "Je joue aussi" : "Ajouter un joueur"}
        >
          <button
            className="lc-btn ghost lc-join-close"
            onClick={() => setAdding(null)}
          >
            Fermer
          </button>
          {/* Over the lobby, not a page change: the running microphone must not stop. */}
          <TableJoin
            navigate={() => {
              if (adding === "self") setVoiceAnswered(true); // the join just asked
              setAdding(null);
            }}
            linkToken={link.split("#")[1]}
            addToPhone={adding === "other"}
          />
        </div>
      )}

      {askVoice && ownSeat && (
        <div
          className="lc-join"
          role="dialog"
          aria-modal="true"
          aria-label="Empreinte vocale"
        >
          <VoiceOnboarding
            sessionId={s.id}
            claim={{
              person: { id: selfId, display_name: ownSeat.player },
              seat: { character: ownSeat.character },
              companion: false,
            }}
            onEnter={() => {
              setVoiceAnswered(true);
              void queries.invalidateQueries({ queryKey: ["roster", s.id] });
            }}
          />
        </div>
      )}

      {viewing && (
        <MemberSheet
          member={
            members.find((row) => row.seat_id === viewing.seat_id) ?? viewing
          }
          onClose={() => setViewing(null)}
        />
      )}
      {editing && (
        <MemberEditor
          sessionId={s.id}
          member={editing}
          onClose={() => setEditing(null)}
        />
      )}
    </div>
  );
}
