import { describe, expect, it } from "vitest";
import {
  classifyMessage,
  citationTitles,
  commandHints,
  initRows,
  insertMention,
  claimMovesIdentity,
  isNearBottom,
  mergeMessages,
  parseLeadingMentions,
  parseBonus,
  parseOptionalSaves,
  parseSaves,
  rollTotal,
  signed,
  type Message,
} from "./lobbyChatLogic";

function message(partial: Partial<Message> & { id: string }): Message {
  return {
    created_at: "2026-11-05T20:00:00Z",
    kind: "say",
    sender_person_id: "p1",
    sender_name: "Alice",
    recipients: [],
    body: "salut",
    data: {},
    ...partial,
  };
}

describe("mentions", () => {
  it("inserts @Name at the start of the text", () => {
    expect(insertMention("", "Alice")).toBe("@Alice ");
    expect(insertMention("bonjour", "Alice")).toBe("@Alice bonjour");
  });
  it("accepts several mentions, newest first", () => {
    const first = insertMention("psst", "Alice");
    expect(insertMention(first, "Bob", ["Alice"])).toBe("@Bob @Alice psst");
  });
  it("does not duplicate a name already addressed", () => {
    expect(insertMention("@Alice psst", "Alice")).toBe("@Alice psst");
    expect(insertMention("@alice psst", "Alice")).toBe("@alice psst");
  });
  it("handles names with spaces and prefers the longest match", () => {
    const names = ["Jean", "Jean Pierre"];
    expect(parseLeadingMentions("@Jean Pierre salut", names)).toEqual({
      mentions: ["Jean Pierre"],
      rest: "salut",
    });
    expect(insertMention("@Jean Pierre salut", "Jean", names)).toBe(
      "@Jean @Jean Pierre salut",
    );
  });
  it("stops at an unknown mention", () => {
    expect(parseLeadingMentions("@Zed salut", ["Alice"])).toEqual({
      mentions: [],
      rest: "@Zed salut",
    });
    expect(parseLeadingMentions("@Alicia salut", ["Alice"]).mentions).toEqual(
      [],
    );
  });
});

describe("classifyMessage", () => {
  it("tints whispers and lists recipients, the viewer being 'vous'", () => {
    const whisper = message({
      id: "1",
      kind: "whisper",
      recipients: [
        { person_id: "p2", name: "Bob" },
        { person_id: "p3", name: "Carol" },
      ],
    });
    const view = classifyMessage(whisper, "p2");
    expect(view.tinted).toBe(true);
    expect(view.to).toEqual(["vous", "Carol"]);
    expect(view.mine).toBe(false);
    expect(classifyMessage(whisper, "p1").mine).toBe(true);
  });
  it("gives roll, init and rule messages a compact style and system messages a discreet one", () => {
    for (const kind of [
      "roll",
      "init",
      "rule_question",
      "rule_answer",
    ] as const)
      expect(classifyMessage(message({ id: kind, kind }), "p1").card).toBe(
        true,
      );
    expect(
      classifyMessage(message({ id: "s", kind: "system" }), "p1").discreet,
    ).toBe(true);
    const plain = classifyMessage(message({ id: "x" }), null);
    expect(plain).toMatchObject({
      card: false,
      tinted: false,
      discreet: false,
      mine: false,
    });
  });
});

describe("init and rolls", () => {
  it("sorts the initiative order by total", () => {
    const rows = initRows({
      order: [
        { name: "Gobelin", roll: 5, bonus: 2, total: 7, npc: true },
        { name: "Alice", roll: 18, bonus: 3, total: 21, npc: false },
        { name: "Bob", roll: 10, bonus: 0, total: 10, npc: false },
        "junk",
        { name: 3 },
      ],
    });
    expect(rows.map((row) => row.name)).toEqual(["Alice", "Bob", "Gobelin"]);
    expect(rows[2].npc).toBe(true);
    expect(initRows({})).toEqual([]);
  });
  it("shows the roll total only when the text does not say it", () => {
    expect(
      rollTotal(
        message({
          id: "r",
          kind: "roll",
          body: "2d6+3 : [4, 4] = 11",
          data: { total: 11 },
        }),
      ),
    ).toBe(null);
    expect(
      rollTotal(
        message({ id: "r", kind: "roll", body: "2d6+3", data: { total: 11 } }),
      ),
    ).toBe(11);
  });
  it("lists rule citation titles once", () => {
    expect(
      citationTitles({
        citations: [{ title: "SRD" }, { title: "SRD" }, { title: "PHB" }, null],
      }),
    ).toEqual(["SRD", "PHB"]);
  });
});

describe("mergeMessages", () => {
  it("dedupes by id and keeps time order", () => {
    const a = message({ id: "a", created_at: "2026-11-05T20:00:00Z" });
    const c = message({ id: "c", created_at: "2026-11-05T20:02:00Z" });
    const b = message({ id: "b", created_at: "2026-11-05T20:01:00Z" });
    const merged = mergeMessages([a, c], [b, a]);
    expect(merged.map((m) => m.id)).toEqual(["a", "b", "c"]);
    expect(mergeMessages(merged, [a])).toBe(merged);
  });
});

describe("commandHints", () => {
  it("shows nothing for plain text", () => {
    expect(commandHints("bonjour")).toEqual([]);
    expect(commandHints("")).toEqual([]);
  });
  it("lists every command for a lone slash", () => {
    expect(commandHints("/").length).toBeGreaterThanOrEqual(7);
  });
  it("shows the assistant with the commands of a lone slash only", () => {
    expect(commandHints("/").at(-1)?.usage).toContain("Merlin");
    expect(commandHints("/r").map((c) => c.name)).not.toContain("Merlin,");
  });
  it("hides the French aliases", () => {
    const names = commandHints("/").map((c) => c.name);
    expect(names).toEqual(
      expect.arrayContaining(["/npc", "/rule", "/who", "/help"]),
    );
    for (const alias of ["/pnj", "/regle", "/qui", "/aide"]) {
      expect(names).not.toContain(alias);
      expect(commandHints(alias)).toEqual([]);
    }
  });
  it("filters by prefix and resolves aliases", () => {
    expect(commandHints("/in").map((c) => c.name)).toEqual(["/init"]);
    expect(commandHints("/r").map((c) => c.name)).toEqual(["/roll", "/rule"]);
    expect(commandHints("/r? portée").map((c) => c.name)).toEqual(["/rule"]);
    expect(commandHints("/roll 2d6").map((c) => c.name)).toEqual(["/roll"]);
    expect(commandHints("/r 1d20").map((c) => c.name)).toEqual(["/roll"]);
    expect(commandHints("/unknown thing")).toEqual([]);
  });
});

describe("join form", () => {
  const blank = { str: "", dex: "", con: "", int: "", wis: "", cha: "" };
  it("requires a whole initiative bonus, 0 included", () => {
    expect(parseBonus("")).toBeNull();
    expect(parseBonus("  ")).toBeNull();
    expect(parseBonus("1.5")).toBeNull();
    expect(parseBonus("abc")).toBeNull();
    expect(parseBonus("51")).toBeNull();
    expect(parseBonus("0")).toBe(0);
    expect(parseBonus("-2")).toBe(-2);
    expect(parseBonus("+3")).toBe(3);
  });
  it("leaves the saves null when nothing is filled", () => {
    expect(parseOptionalSaves(blank)).toBeNull();
    expect(parseOptionalSaves({ ...blank, dex: "  " })).toBeNull();
  });
  it("accepts some saves, a blank one counting as 0 like the sheet", () => {
    expect(parseOptionalSaves({ ...blank, dex: "3", wis: "0" })).toEqual({
      str: 0,
      dex: 3,
      con: 0,
      int: 0,
      wis: 0,
      cha: 0,
    });
  });
  it("rejects an invalid save, within the server's bounds", () => {
    expect(parseOptionalSaves({ ...blank, dex: "1.5" })).toBeUndefined();
    expect(parseOptionalSaves({ ...blank, dex: "31" })).toBeUndefined();
    expect(parseOptionalSaves({ ...blank, dex: "-21" })).toBeUndefined();
    expect(parseOptionalSaves({ ...blank, dex: "30" })?.dex).toBe(30);
  });
});

describe("scroll", () => {
  it("is stuck to the bottom within a small margin", () => {
    expect(
      isNearBottom({ scrollHeight: 1000, scrollTop: 560, clientHeight: 400 }),
    ).toBe(true);
    expect(
      isNearBottom({ scrollHeight: 1000, scrollTop: 300, clientHeight: 400 }),
    ).toBe(false);
  });
});

describe("saving throws", () => {
  const blank = { str: "", dex: "2", con: "-1", int: " 3 ", wis: "0", cha: "" };
  it("reads bonuses, an empty field meaning 0", () => {
    expect(parseSaves(blank)).toEqual({
      str: 0,
      dex: 2,
      con: -1,
      int: 3,
      wis: 0,
      cha: 0,
    });
  });
  it("refuses anything that is not a whole number", () => {
    expect(parseSaves({ ...blank, dex: "1.5" })).toBeNull();
    expect(parseSaves({ ...blank, dex: "abc" })).toBeNull();
  });
  it("always shows the sign", () => {
    expect([signed(2), signed(0), signed(-1)]).toEqual(["+2", "+0", "-1"]);
  });
});

describe("claimMovesIdentity", () => {
  const me = { id: "me" };
  it("is true when the claim signs this browser in as someone else", () => {
    expect(
      claimMovesIdentity({ companion: false, person: { id: "new" } }, null),
    ).toBe(true);
    expect(
      claimMovesIdentity({ companion: false, person: { id: "held" } }, me),
    ).toBe(true);
  });
  it("is false for a companion or the account's own seat: the microphone keeps running", () => {
    expect(
      claimMovesIdentity({ companion: true, person: { id: "added" } }, me),
    ).toBe(false);
    expect(
      claimMovesIdentity({ companion: false, person: { id: "me" } }, me),
    ).toBe(false);
  });
});
