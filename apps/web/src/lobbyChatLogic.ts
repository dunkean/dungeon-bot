// Pure helpers of the lobby chat (no React): types of the lobby contract, mention insertion, message
// classification, command hints. Kept apart so they can be unit tested.

export type Npc = { id?: string; name: string; initiative_bonus: number };
export const SAVE_LABELS = {
  str: "FOR",
  dex: "DEX",
  con: "CON",
  int: "INT",
  wis: "SAG",
  cha: "CHA",
} as const;
export type SaveKey = keyof typeof SAVE_LABELS;
export const SAVE_KEYS = Object.keys(SAVE_LABELS) as SaveKey[];
export type Saves = Record<SaveKey, number>;

export const INITIATIVE_BONUS_LIMIT = 50;
export const SAVE_MIN = -20;
export const SAVE_MAX = 30;

/** A required whole number, within the server's bounds: blank is no answer, 0 is one. */
export function parseBonus(text: string): number | null {
  const trimmed = text.trim();
  const value = Number(trimmed);
  return trimmed !== "" &&
    Number.isInteger(value) &&
    Math.abs(value) <= INITIATIVE_BONUS_LIMIT
    ? value
    : null;
}

/** Saves of the join form: null when none is filled, undefined when one is invalid. */
export function parseOptionalSaves(
  draft: Record<SaveKey, string>,
): Saves | null | undefined {
  if (SAVE_KEYS.every((key) => !draft[key].trim())) return null;
  const saves = parseSaves(draft);
  if (!saves) return undefined;
  return SAVE_KEYS.every(
    (key) => saves[key] >= SAVE_MIN && saves[key] <= SAVE_MAX,
  )
    ? saves
    : undefined;
}

/** Draft inputs to saving throw bonuses; empty means 0, null when one is not a whole number. */
export function parseSaves(draft: Record<SaveKey, string>): Saves | null {
  const saves = {} as Saves;
  for (const key of SAVE_KEYS) {
    const text = draft[key].trim();
    const value = text === "" ? 0 : Number(text);
    if (!Number.isInteger(value)) return null;
    saves[key] = value;
  }
  return saves;
}

export const signed = (value: number) =>
  value >= 0 ? `+${value}` : String(value);

export type Client = "phone" | "pc";
export type Stream = {
  device_id: string;
  client: Client;
  state: "on" | "muted" | "cut";
};
export type Member = {
  seat_id: string;
  person_id: string | null;
  player: string;
  character: string | null;
  role: "gm" | "player";
  is_manager: boolean;
  online: boolean;
  /** Where this person is connected right now. */
  clients: Client[];
  /** Added on someone else's device (`host`), with no connection of their own. */
  added: boolean;
  host: string | null;
  mic: "on" | "muted" | "cut" | "off";
  /** The audio streams open for this person: only sent to the lobby manager. */
  streams: Stream[];
  initiative_bonus: number;
  npcs: Npc[];
  voice_ready: boolean;
  /** Only sent for your own seat, or to the GM and the lobby manager. */
  saves?: Saves | null;
};
export type Roster = { members: Member[]; me: string; manager: boolean };

export const CLIENT_ICON: Record<Client, string> = { phone: "📱", pc: "💻" };
export const MIC_BADGE: Record<Member["mic"], [string, string]> = {
  on: ["🎤 on", "Micro actif"],
  muted: ["🔇 pause", "Micro en pause"],
  cut: ["🚫 coupé", "Flux coupé par l’organisateur"],
  off: ["off", "Micro éteint"],
};

/** What follows a name: added on someone's device, or the devices this person is on. */
export function connectionBadges(
  member: Pick<Member, "added" | "host" | "clients">,
): { icon: string; title: string }[] {
  if (member.added)
    return [
      {
        icon: "➕",
        title: member.host
          ? `Joueur ajouté sur l’appareil de ${member.host}`
          : "Joueur ajouté",
      },
    ];
  return member.clients.map((client) => ({
    icon: CLIENT_ICON[client],
    title: client === "phone" ? "Sur un téléphone" : "Sur un PC",
  }));
}

export type MessageKind =
  | "say"
  | "whisper"
  | "me"
  | "system"
  | "roll"
  | "init"
  | "rule_question"
  | "rule_answer"
  | "save";
export type Message = {
  id: string;
  created_at: string;
  kind: MessageKind;
  sender_person_id: string | null;
  sender_name: string | null;
  recipients: { person_id: string; name: string }[];
  body: string;
  data: Record<string, unknown>;
};
export type ChatPage = { messages: Message[]; cursor: string | null };
export type ChatState = { messages: Message[]; cursor: string | null };

/* ---------- mentions ---------- */

/** Names a member can be addressed by: player name and character name. */
export function mentionNames(
  member: Pick<Member, "player" | "character">,
): string[] {
  return [member.player, member.character || ""].filter(Boolean);
}

/**
 * Leading `@Name` mentions of a text, resolved against the known names (longest match first, case
 * insensitive, names may contain spaces), as the server does. Returns the names found and the rest.
 */
export function parseLeadingMentions(
  text: string,
  names: string[],
): { mentions: string[]; rest: string } {
  const sorted = [...new Set(names.filter(Boolean))].sort(
    (a, b) => b.length - a.length,
  );
  const mentions: string[] = [];
  let rest = text;
  for (;;) {
    const trimmed = rest.replace(/^\s+/, "");
    if (!trimmed.startsWith("@")) break;
    const after = trimmed.slice(1);
    const hit = sorted.find((name) => {
      if (
        !after.toLocaleLowerCase("fr").startsWith(name.toLocaleLowerCase("fr"))
      )
        return false;
      const next = after.charAt(name.length);
      return next === "" || /\s/.test(next);
    });
    if (!hit) break;
    mentions.push(hit);
    rest = after.slice(hit.length);
  }
  return { mentions, rest: rest.replace(/^\s+/, "") };
}

/** Insert `@Name ` at the start of the text (several allowed, never twice for the same name). */
export function insertMention(
  text: string,
  name: string,
  known: string[] = [],
): string {
  const tag = `@${name} `;
  const { mentions } = parseLeadingMentions(text, [...known, name]);
  if (
    mentions.some(
      (mention) =>
        mention.toLocaleLowerCase("fr") === name.toLocaleLowerCase("fr"),
    )
  )
    return text;
  return tag + text;
}

function findTag(text: string, name: string): number {
  const haystack = text.toLocaleLowerCase("fr");
  const tag = `@${name}`.toLocaleLowerCase("fr");
  for (
    let index = haystack.indexOf(tag);
    index >= 0;
    index = haystack.indexOf(tag, index + 1)
  )
    if (!/[\p{L}\p{N}]/u.test(text[index + tag.length] ?? "")) return index;
  return -1;
}

/**
 * Names picked from the list always lead what is sent, whatever the order of the events behind the text:
 * a keystroke landing before the tag must not turn a whisper into a public message. A tag that cannot be
 * found goes back in front, so the worst outcome is a whisper or a refusal, never a public line.
 */
export function leadMentions(
  text: string,
  picked: string[],
  known: string[] = [],
): string {
  const { mentions, rest: body } = parseLeadingMentions(text, [
    ...known,
    ...picked,
  ]);
  const led = new Set(mentions.map((name) => name.toLocaleLowerCase("fr")));
  const missing = picked.filter(
    (name) => !led.has(name.toLocaleLowerCase("fr")),
  );
  if (!missing.length) return text;
  // Tags already in front stay there: "@Jean Pierre" must not lose a piece to a picked "Jean".
  const lead = text.slice(0, text.length - body.length);
  let rest = body;
  const tags: string[] = [];
  // Longest first: "@Jean" must not take a piece of "@Jean Pierre".
  for (const name of [...missing].sort((a, b) => b.length - a.length)) {
    const index = findTag(rest, name);
    tags.push(`@${name}`);
    if (index < 0) continue;
    const end = index + name.length + 1;
    rest = rest.slice(0, index) + rest.slice(end).replace(/^ /, "");
  }
  return `${tags.join(" ")} ${lead}${rest.trimStart()}`.trim();
}

/** The sender deleted a tag: only a shorter line can drop a pick. Any other change keeps it. */
export function keepPicks(
  before: string,
  after: string,
  picked: string[],
): string[] {
  if (after.length >= before.length) return picked;
  return picked.filter((name) => findTag(after, name) >= 0);
}

/** Did this seat claim change who the browser is? A companion or an account's own seat leaves it as is. */
export function claimMovesIdentity(
  claim: { companion: boolean; person: { id: string } },
  me: { id: string } | null | undefined,
): boolean {
  return !claim.companion && claim.person.id !== me?.id;
}

/* ---------- message classification ---------- */

export type MessageView = {
  kind: MessageKind;
  mine: boolean;
  /** Whispers get a tint; roll / init / rule answers a compact "card" style. */
  tinted: boolean;
  card: boolean;
  discreet: boolean;
  /** Recipient names for a whisper, with the viewer shown as "vous". */
  to: string[];
};

const CARD_KINDS: MessageKind[] = [
  "roll",
  "init",
  "rule_question",
  "rule_answer",
  "save",
];

export function classifyMessage(
  message: Message,
  selfId: string | null,
): MessageView {
  const kind: MessageKind = message.kind;
  return {
    kind,
    mine: !!selfId && message.sender_person_id === selfId,
    tinted: kind === "whisper",
    card: CARD_KINDS.includes(kind),
    discreet: kind === "system",
    to:
      kind === "whisper"
        ? message.recipients.map((r) =>
            selfId && r.person_id === selfId ? "vous" : r.name,
          )
        : [],
  };
}

export type InitRow = {
  name: string;
  roll: number;
  bonus: number;
  total: number;
  npc: boolean;
};

/** The `/init` result sorted by total (highest first), tolerant of a missing or malformed payload. */
export function initRows(data: Record<string, unknown>): InitRow[] {
  const raw = Array.isArray(data.order) ? data.order : [];
  const rows: InitRow[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const row = item as Record<string, unknown>;
    if (typeof row.name !== "string" || typeof row.total !== "number") continue;
    rows.push({
      name: row.name,
      roll: typeof row.roll === "number" ? row.roll : row.total,
      bonus: typeof row.bonus === "number" ? row.bonus : 0,
      total: row.total,
      npc: row.npc === true,
    });
  }
  // Stable: keep the server order for ties (it already breaks them).
  return rows
    .map((row, index) => ({ row, index }))
    .sort((a, b) => b.row.total - a.row.total || a.index - b.index)
    .map(({ row }) => row);
}

export type SaveRow = {
  name: string;
  roll: number;
  bonus: number;
  total: number;
  passed: boolean | null;
  missing_bonus: boolean;
};

/** Rows of a secret group save, highest first, tolerant of a malformed payload. */
export function saveRows(data: Record<string, unknown>): SaveRow[] {
  const raw = Array.isArray(data.rows) ? data.rows : [];
  const rows: SaveRow[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const row = item as Record<string, unknown>;
    if (typeof row.name !== "string" || typeof row.total !== "number") continue;
    rows.push({
      name: row.name,
      roll: typeof row.roll === "number" ? row.roll : row.total,
      bonus: typeof row.bonus === "number" ? row.bonus : 0,
      total: row.total,
      passed: typeof row.passed === "boolean" ? row.passed : null,
      missing_bonus: row.missing_bonus === true,
    });
  }
  return rows.sort((a, b) => b.total - a.total);
}

/** "d'après les 5 dernières répliques", for an answer read from the transcript. */
export function contextLabel(data: Record<string, unknown>): string {
  const lines = data.context_lines;
  if (typeof lines !== "number") return "";
  return lines === 1
    ? "d’après la dernière réplique"
    : `d’après les ${lines} dernières répliques`;
}

export function citationTitles(data: Record<string, unknown>): string[] {
  const raw = Array.isArray(data.citations) ? data.citations : [];
  const titles = raw
    .map((item) =>
      item &&
      typeof item === "object" &&
      typeof (item as { title?: unknown }).title === "string"
        ? (item as { title: string }).title
        : "",
    )
    .filter(Boolean);
  return [...new Set(titles)];
}

export function rollTotal(message: Message): number | null {
  const total = message.data?.total;
  if (typeof total !== "number") return null;
  return message.body.includes(String(total)) ? null : total;
}

/* ---------- chat state merge ---------- */

/** Merge messages by id (the same message may come from a POST reply and from a refetch). */
export function mergeMessages(
  current: Message[],
  incoming: Message[],
): Message[] {
  if (!incoming.length) return current;
  const known = new Set(current.map((message) => message.id));
  const added = incoming.filter((message) => {
    if (known.has(message.id)) return false;
    known.add(message.id);
    return true;
  });
  if (!added.length) return current;
  return [...current, ...added]
    .map((message, index) => ({ message, index }))
    .sort(
      (a, b) =>
        a.message.created_at.localeCompare(b.message.created_at) ||
        a.index - b.index,
    )
    .map(({ message }) => message);
}

/* ---------- commands ---------- */

export const COMMANDS: { name: string; usage: string; help: string }[] = [
  {
    name: "/init",
    usage: "/init",
    help: "Lance l’initiative pour tout le monde",
  },
  { name: "/roll", usage: "/roll 2d6+3", help: "Lance des dés (alias /r)" },
  { name: "/me", usage: "/me sourit", help: "Décrit une action" },
  {
    name: "/npc",
    usage: "/npc Gobelin +2 x4",
    help: "Ajoute un PNJ ou un groupe (/npc -Gobelin, /npc -all, /npc)",
  },
  { name: "/next", usage: "/next", help: "Tour suivant (MJ ou organisateur)" },
  { name: "/turn", usage: "/turn", help: "À qui le tour ?" },
  {
    name: "/rule",
    usage: "/rule question",
    help: "Question de règle écrite",
  },
  {
    name: "/ask",
    usage: "/ask 5 question",
    help: "Question sur les dernières répliques",
  },
  { name: "/who", usage: "/who", help: "Qui est à la table" },
  { name: "/help", usage: "/help", help: "Liste des commandes" },
];

/** Only offered to the GM and the managers: for anyone else the server refuses it. */
export const LEAD_COMMANDS: typeof COMMANDS = [
  {
    name: "/save",
    usage: "/save dex 14",
    help: "Jet de sauvegarde secret de tous les joueurs, DD facultatif",
  },
];

/** The assistant, named at the start of a line: shown with the commands, it is no command. */
export const WAKE_HINT = {
  name: "Merlin,",
  usage: "Merlin, ta question ?",
  help: "Question de règle, à l’écrit ou à voix haute",
};

/** Commands matching what is being typed: only while the input starts with `/`. */
export function commandHints(input: string, lead = false): typeof COMMANDS {
  if (!input.startsWith("/")) return [];
  const commands = lead ? [...COMMANDS, ...LEAD_COMMANDS] : COMMANDS;
  if (input === "/") return [...commands, WAKE_HINT];
  const token = input.split(/\s/, 1)[0].toLocaleLowerCase("fr");
  const aliases: Record<string, string> = { "/r": "/roll", "/r?": "/rule" };
  const typed = input.includes(" ") ? (aliases[token] ?? token) : token;
  const exact = commands.find((command) => command.name === typed);
  if (input.includes(" ")) return exact ? [exact] : [];
  const starts = commands.filter((command) => command.name.startsWith(typed));
  const alias = Object.entries(aliases)
    .filter(([key]) => key.startsWith(typed))
    .map(([, name]) => commands.find((command) => command.name === name))
    .filter((command): command is (typeof COMMANDS)[number] => !!command);
  return [...new Set([...starts, ...alias])];
}

/* ---------- misc ---------- */

export function isNearBottom(el: {
  scrollHeight: number;
  scrollTop: number;
  clientHeight: number;
}): boolean {
  return el.scrollHeight - el.scrollTop - el.clientHeight < 64;
}

export function newClientId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function")
    return crypto.randomUUID();
  const bytes = new Uint8Array(16);
  if (typeof crypto !== "undefined") crypto.getRandomValues(bytes);
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export function clockTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleTimeString("fr-FR", {
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** Stable colour index of a name (hue), so one person keeps one colour. */
export function nameHue(name: string): number {
  let hash = 0;
  for (const char of name) hash = (hash * 31 + char.charCodeAt(0)) >>> 0;
  return hash % 360;
}

/** "mm:ss" of a session offset in milliseconds. */
export function offsetClock(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = total % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  return hours
    ? `${hours}:${pad(minutes)}:${pad(seconds)}`
    : `${pad(minutes)}:${pad(seconds)}`;
}

/** True when an organiser shows the player page on this device: only someone seated has one. */
export function managesAsPlayer(
  canManage: boolean,
  seated: boolean,
  wanted: boolean,
): boolean {
  return canManage && seated && wanted;
}

/** Whether a transcript line belongs to the fiction: rules talk and unclassified lines stay neutral. */
export function gameTone(
  category?: string | null,
): "in-game" | "off-game" | null {
  if (category === "IN_CHARACTER" || category === "GM_NARRATION")
    return "in-game";
  return category === "OUT_OF_CHARACTER" ? "off-game" : null;
}

/** Changes with each new or rewritten last line, also once the shown list is capped and its length stays put. */
export function newestLine(
  rows: {
    utterance_id: string;
    text?: string | null;
    raw_text?: string | null;
  }[],
): string {
  const row = rows[rows.length - 1];
  return row ? `${row.utterance_id}:${row.text}:${row.raw_text}` : "";
}
