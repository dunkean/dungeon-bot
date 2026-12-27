// The lobby as real people use it, against the real API and worker in demo mode: each browser context
// is one device. The steps share one table, so they run in order and stop at the first failure.
// Speech is the fake microphone and the demo worker: this proves the flows, not recognition quality.
import type { Browser, Locator, Page } from "@playwright/test";
import { expect, test } from "./fixtures";

const baseURL = process.env.DUNGEONBOT_TEST_URL || "http://localhost:5173";
const PHONE = { width: 390, height: 780 };
const DESKTOP = { width: 1400, height: 820 };
const MIC_ON = "Couper mon micro";
const MIC_OFF = "Activer mon micro";

type Member = {
  seat_id: string;
  person_id: string | null;
  player: string;
  character: string | null;
  online: boolean;
  mic: "on" | "muted" | "off";
  voice_ready: boolean;
  npcs: { name: string }[];
  saves: Record<string, number | null> | null;
};
type Roster = { members: Member[]; me: string };
type SocketLog = [kind: "open" | "close", url: string, code?: number][];
declare global {
  interface Window {
    sockets: SocketLog;
  }
}

/** A device: its own cookies and storage, and a log of its sockets with their close codes. */
async function device(browser: Browser, viewport = DESKTOP) {
  const context = await browser.newContext({
    baseURL,
    viewport,
    permissions: ["microphone"],
  });
  await context.addInitScript(() => {
    window.sockets = [];
    const Native = window.WebSocket;
    window.WebSocket = class extends Native {
      constructor(...args: ConstructorParameters<typeof WebSocket>) {
        super(...args);
        const url = String(args[0]);
        window.sockets.push(["open", url]);
        this.addEventListener("close", (event) =>
          window.sockets.push(["close", url, event.code]),
        );
      }
    };
  });
  return context.newPage();
}

const audioSockets = (page: Page) =>
  page.evaluate(() =>
    window.sockets.filter(([, url]) => url.includes("/audio")),
  );

async function call(page: Page, route: string, data = {}) {
  const cookies = await page.context().cookies();
  return page.request.post(`/api/v1${route}`, {
    data,
    headers: {
      Origin: new URL(page.url()).origin,
      "X-CSRF-Token":
        cookies.find((cookie) => cookie.name === "db_csrf")?.value || "",
    },
  });
}

async function fillPersona(
  scope: Locator,
  persona: { player?: string; character: string; bonus?: string; gm?: boolean },
) {
  const name = scope.getByLabel("Ton prénom (joueur)");
  if (persona.player) await name.fill(persona.player);
  else await expect(name).toHaveCount(0); // an account is not asked for the name it already has
  await scope.getByLabel("Ton personnage").fill(persona.character);
  const proceed = scope.getByRole("button", { name: "Continuer" });
  await expect(proceed).toBeDisabled(); // the initiative is required
  await scope.getByLabel("Bonus d’initiative").fill(persona.bonus ?? "0");
  if (persona.gm) await scope.getByLabel("Je suis le MJ").check();
  await proceed.click();
}

/** Three full takes: the server wants 20 s of speech. */
async function recordVoice(scope: Locator) {
  for (const name of [
    "Commencer l’enregistrement",
    "Prise suivante",
    "Prise suivante",
  ]) {
    await scope.getByRole("button", { name }).click({ timeout: 15000 });
    // Seen first: toBeHidden alone passes at once while a slow device is still opening the microphone.
    const stop = scope.getByRole("button", { name: "Terminer la prise" });
    await expect(stop).toBeVisible({ timeout: 15000 });
    await expect(stop).toBeHidden({ timeout: 30000 });
  }
  await scope
    .getByRole("button", { name: "Valider ma voix" })
    .click({ timeout: 15000 });
  await scope
    .getByRole("button", { name: "Entrer dans le lobby" })
    .click({ timeout: 15000 });
}

async function say(page: Page, text: string) {
  await page.getByLabel("Message").fill(text);
  await page.getByLabel("Message").press("Enter");
  await expect(page.getByLabel("Message")).toHaveValue("");
}

const chat = (page: Page) => page.locator(".lc-chat .lc-list");

async function openMembers(page: Page) {
  const toggle = page.locator(".lc-members-toggle");
  if (!(await toggle.isVisible())) return;
  if (!(await page.locator(".lc-members.open").count())) await toggle.click();
  await expect(page.locator(".lc-members.open")).toBeVisible();
}

const member = (page: Page, name: string) =>
  page.locator(".lc-members .lc-member", { hasText: name });

async function pressLong(page: Page, target: Locator) {
  await target.hover();
  await page.mouse.down();
  await page.waitForTimeout(700);
  await page.mouse.up();
}

test.describe("lobby chat", () => {
  test.describe.configure({ mode: "serial", timeout: 240000 });

  let sessionId: string;
  let link: string;
  let owner: Page;
  let ownerTab: Page;
  let admin: Page;
  let gm: Page;
  let player: Page;
  let playerTab: Page;
  let second: Page;
  const frames: string[] = [];

  const roster = async (page: Page) =>
    page.evaluate(
      async (id) =>
        (await (await fetch(`/api/v1/sessions/${id}/roster`)).json()) as Roster,
      sessionId,
    );
  const row = async (page: Page, name: string) =>
    (await roster(page)).members.find((item) => item.player === name);
  const micOf = (page: Page, name: string) =>
    expect.poll(async () => (await row(page, name))?.mic, { timeout: 12000 });
  const identity = (page: Page) =>
    page.evaluate(
      async () =>
        (await (await fetch("/api/v1/me")).json()).person
          .display_name as string,
    );

  test.afterAll(async () => {
    for (const page of [owner, admin, gm, player, second])
      await page?.context().close();
  });

  test("the owner gets the table link, extra connections disturb nothing", async ({
    browser,
  }) => {
    owner = await device(browser);
    await owner.goto("/");
    expect(
      (
        await call(owner, "/auth/register", {
          email: `lobby-chat-${Date.now()}@example.org`,
          password: "A-test-passphrase-123",
          display_name: "Robin Owner",
        })
      ).ok(),
    ).toBe(true);
    const campaign = await (
      await call(owner, "/campaigns", { name: "Les brumes" })
    ).json();
    const session = await (
      await call(owner, `/campaigns/${campaign.id}/sessions`, {
        title: "Soirée lobby",
      })
    ).json();
    sessionId = session.id;
    await owner.goto(`/sessions/${sessionId}`);
    await owner
      .getByRole("button", { name: "Créer le lien de la table" })
      .click();
    await expect(owner.locator(".lobby-chat")).toBeVisible();
    await owner.getByRole("button", { name: /Lien/ }).click();
    link = await owner.locator(".lc-popover code").innerText();
    expect(link).toContain("/t#");
    await owner.keyboard.press("Escape");

    const adminLink = await (
      await call(owner, `/sessions/${sessionId}/admin-link`)
    ).json();
    admin = await device(browser);
    await admin.goto(adminLink.url);
    await expect(admin.locator(".lobby-chat")).toBeVisible();
    ownerTab = await owner.context().newPage();
    await ownerTab.goto(`/sessions/${sessionId}`);
    await expect(ownerTab.locator(".lobby-chat")).toBeVisible();

    for (const page of [owner, ownerTab, admin]) {
      const seen = await roster(page);
      expect(seen.members.map((item) => item.player)).toEqual(["Robin Owner"]);
      expect(seen.members[0].online).toBe(true);
    }
    await ownerTab.close();
    // Without a seat the owner runs the table: a microphone is an extra source, attributed to nobody.
    await expect(owner.getByRole("button", { name: MIC_OFF })).toHaveAttribute(
      "title",
      /attribuée à personne/,
    );
  });

  test("a table link creates a GM and a player, no consent step, voice included", async ({
    browser,
  }) => {
    gm = await device(browser, PHONE);
    await gm.goto(link);
    const gmJoin = gm.locator("main, body").first();
    await fillPersona(gmJoin, {
      player: "Marie Dupont",
      character: "Elara",
      bonus: "3",
      gm: true,
    });
    await recordVoice(gmJoin);
    await expect(gm.locator(".lobby-chat")).toBeVisible();

    player = await device(browser, PHONE);
    await player.goto(link);
    const join = player.locator("main, body").first();
    await join.getByRole("tab", { name: "Nouveau" }).click();
    await fillPersona(join, {
      player: "Jean Claude",
      character: "Thorin",
      bonus: "-1",
    });
    await recordVoice(join);
    await expect(player.locator(".lobby-chat")).toBeVisible();

    const members = (await roster(owner)).members;
    expect(members.map((item) => item.player).sort()).toEqual([
      "Jean Claude",
      "Marie Dupont",
      "Robin Owner",
    ]);
    const marie = await row(gm, "Marie Dupont");
    expect(marie?.voice_ready).toBe(true);
    await expect(gm.locator(".lc-tabs")).toHaveCount(0);
  });

  test("Reprendre skips the voice, a persona keeps one member with two mics", async ({
    browser,
  }) => {
    second = await device(browser, PHONE);
    await second.goto(link);
    const join = second.locator("main, body").first();
    await join.locator(".seat-choice", { hasText: "Jean Claude" }).click();
    await expect(second.locator(".lobby-chat")).toBeVisible();
    expect(await identity(second)).toBe("Jean Claude");
    expect((await roster(player)).me).toBe((await roster(second)).me);
    await expect(player.locator(".lobby-chat")).toBeVisible();

    // Armed in two tabs of one device before the launch: they share a device id.
    playerTab = await player.context().newPage();
    await playerTab.setViewportSize(PHONE);
    await playerTab.goto(`/sessions/${sessionId}`);
    await expect(playerTab.locator(".lobby-chat")).toBeVisible();
    for (const page of [player, playerTab, second, gm]) {
      if (page === playerTab) {
        // A tab reuses the device once its own session poll has shown it.
        await playerTab.waitForResponse(
          async (reply) =>
            reply.url().endsWith(`/sessions/${sessionId}`) &&
            (await reply.json()).devices.length > 0,
        );
        await playerTab.waitForTimeout(200);
      }
      const ready = page.waitForResponse(
        (reply) =>
          reply.request().method() === "PATCH" &&
          /\/devices\/[^/]+$/.test(reply.url()),
      );
      await page.getByRole("button", { name: MIC_OFF }).click();
      expect((await ready).ok()).toBe(true);
    }

    await owner.getByRole("button", { name: "Lancer" }).click();
    await expect(owner.locator(".lc-status")).toContainText("En direct");
    await micOf(owner, "Jean Claude").toBe("on");
    await expect(second.getByRole("button", { name: MIC_ON })).toBeVisible({
      timeout: 12000,
    });

    // One tab won the device. The other was told once and stopped: no loop on 4409.
    await second.waitForTimeout(6000);
    const closes = [
      ...(await audioSockets(player)),
      ...(await audioSockets(playerTab)),
    ].filter(([kind, , code]) => kind === "close" && code === 4409);
    expect(closes).toHaveLength(1);
    const members = (await roster(owner)).members;
    expect(
      members.filter((item) => item.player === "Jean Claude"),
    ).toHaveLength(1);
    await playerTab.close();
    // The losing tab may be the one kept: this device must end up streaming.
    if (await player.getByRole("button", { name: MIC_OFF }).count())
      await player.getByRole("button", { name: MIC_OFF }).click();
    await expect(player.getByRole("button", { name: MIC_ON })).toBeVisible({
      timeout: 15000,
    });

    // One device muted, the other still recording: the person stays "on".
    await second.getByRole("button", { name: MIC_ON }).click();
    await second.waitForTimeout(1500);
    await micOf(owner, "Jean Claude").toBe("on");
    await second.getByRole("button", { name: "Reprendre mon micro" }).click();
  });

  test("chat: realtime, mentions, whispers and an unknown name", async () => {
    owner.on("websocket", (socket) =>
      socket.on("framereceived", (frame) => frames.push(String(frame.payload))),
    );
    await owner.reload();
    await expect(owner.locator(".lobby-chat")).toBeVisible();

    await say(second, "Bonjour tout le monde");
    // The fallback poll takes 4 s: arriving sooner means the events socket did it.
    for (const page of [owner, gm, player])
      await expect(chat(page)).toContainText("Bonjour tout le monde", {
        timeout: 3500,
      });

    await openMembers(gm);
    await member(gm, "Jean Claude").click();
    await expect(gm.getByLabel("Message")).toHaveValue("@Jean Claude ");
    await gm.getByLabel("Message").pressSequentially("le secret du donjon");
    await gm.getByLabel("Message").press("Enter");
    for (const page of [player, second])
      await expect(chat(page)).toContainText("le secret du donjon");

    // Two names, then type: the caret must land after them or the text goes public.
    await member(owner, "Marie Dupont").click();
    await member(owner, "Jean Claude").click();
    await expect(owner.getByLabel("Message")).toHaveValue(
      "@Jean Claude @Marie Dupont ",
    );
    await owner.getByLabel("Message").pressSequentially("réunion privée");
    await expect(owner.getByLabel("Message")).toHaveValue(
      "@Jean Claude @Marie Dupont réunion privée",
    );
    await owner.getByLabel("Message").press("Enter");
    await expect(chat(gm).locator(".lc-msg.whisper").last()).toContainText(
      "réunion privée",
    );
    await expect(chat(player).locator(".lc-msg.whisper").last()).toContainText(
      "réunion privée",
    );

    // A later public message fences the check: anything visible to the owner has arrived.
    await say(gm, "Fin des apartés");
    await expect(chat(owner)).toContainText("Fin des apartés");
    await expect(chat(owner)).not.toContainText("le secret du donjon");
    const seen = await owner.evaluate(
      async (id) =>
        await (await fetch(`/api/v1/sessions/${id}/chat?limit=200`)).text(),
      sessionId,
    );
    expect(seen).not.toContain("le secret du donjon");
    expect(frames.join("\n")).not.toContain("le secret du donjon");
    expect(frames.join("\n")).toContain("chat.message");

    await player.getByLabel("Message").fill("@Personne salut");
    await player.getByLabel("Message").press("Enter");
    await expect(player.locator(".lc-composer .lc-error")).toContainText(
      "Personne à ce nom ici",
    );
    await expect(player.getByLabel("Message")).toHaveValue("@Personne salut");
    await player.getByLabel("Message").fill("");
    await expect(player.locator(".lc-composer .lc-error")).toHaveCount(0);
  });

  test("commands: NPCs, initiative, dice, emote, rule question, help", async () => {
    await say(gm, "/npc Chef Orque -1");
    await expect(chat(gm)).toContainText("PNJ enregistré : Chef Orque (-1)");
    await say(gm, "/npc Gobelin +2 x4");
    await expect(chat(gm)).toContainText(
      "PNJ enregistrés : Gobelin 1 à Gobelin 4 (+2)",
    );
    await say(player, "/npc Interdit +1");
    await expect(chat(player)).toContainText("Seul le MJ ou l'organisateur");

    await say(player, "/init");
    const init = chat(owner).locator(".lc-msg.init").last();
    await expect(init.locator("li", { hasText: "Gobelin" })).toHaveCount(4);
    for (const name of ["Gobelin 1", "Gobelin 2", "Gobelin 3", "Gobelin 4"])
      await expect(init).toContainText(name);
    await expect(init).toContainText("Chef Orque");
    await expect(init).toContainText("Elara");
    await expect(init).toContainText("Thorin");
    await expect(chat(gm).locator(".lc-msg.init")).toHaveCount(1);

    await say(owner, "/roll 2d6+3");
    await expect(chat(gm).locator(".lc-msg.roll").last()).toContainText(
      /2d6\+3 : \[\d, \d\] \+ 3 = \d+/,
    );
    await say(player, "/me sourit");
    await expect(chat(gm).locator(".lc-msg.me").last()).toContainText(
      "Jean Claude sourit",
    );

    await say(player, "/rule portée d'une boule de feu");
    await expect(chat(gm).locator(".lc-msg.question").last()).toContainText(
      "portée d'une boule de feu",
    );
    await expect(chat(gm).locator(".lc-msg.answer").last()).toContainText(
      "pour Jean Claude",
      { timeout: 15000 },
    );

    // Merlin, written: a question goes to the rule agent, and the answer reaches the whole table.
    await say(player, "Merlin, comment fonctionne la concentration ?");
    for (const page of [owner, gm, second]) {
      await expect(chat(page).locator(".lc-msg.question").last()).toContainText(
        "comment fonctionne la concentration",
      );
      await expect(chat(page).locator(".lc-msg.answer")).toHaveCount(2, {
        timeout: 15000,
      });
    }
    const answer = await owner.evaluate(
      async (id) =>
        (
          await (await fetch(`/api/v1/sessions/${id}/chat?limit=200`)).json()
        ).messages.at(-1),
      sessionId,
    );
    expect(answer.kind).toBe("rule_answer");
    expect(answer.data.asker).toContain("Jean Claude");

    // The name in play is table talk.
    await say(player, "Merlin est mort");
    await expect(chat(gm)).toContainText("Merlin est mort");
    await expect(chat(gm).locator(".lc-msg.question")).toHaveCount(2);

    // Ordering the initiative is for the table lead: the refusal stays private.
    const refused = "Seul le MJ ou l'organisateur peut lancer l'initiative";
    await say(player, "Merlin, lance l'init");
    await expect(chat(player)).toContainText(refused);
    await say(gm, "Merlin, lance l'init");
    for (const page of [owner, player])
      await expect(chat(page).locator(".lc-msg.init")).toHaveCount(2);
    await expect(chat(owner)).not.toContainText(refused);

    await say(player, "/who");
    await expect(chat(player)).toContainText("● Marie Dupont (Elara) · MJ");
    await say(player, "/help");
    await expect(chat(player)).toContainText("/roll 2d6+3 (ou /r)");
    await say(gm, "Après l'aide");
    await expect(chat(owner)).toContainText("Après l'aide");
    await expect(chat(owner)).not.toContainText("/roll 2d6+3 (ou /r)");
  });

  test("sheets: own edit, GM long press and right click, nothing for a player", async () => {
    await openMembers(player);
    await player.locator(".lc-members .lc-member.own").click();
    const editor = player.getByRole("dialog");
    await editor.getByLabel("Personnage").fill("Thorin Écu-de-Chêne");
    await editor.getByLabel("Bonus d’initiative").fill("4");
    await editor.getByLabel("DEX").fill("7");
    await editor.getByRole("button", { name: "Enregistrer" }).click();
    await expect(editor).toBeHidden();
    const own = await row(player, "Jean Claude");
    expect(own?.character).toBe("Thorin Écu-de-Chêne");
    expect(own?.saves?.dex).toBe(7);

    await openMembers(gm);
    await pressLong(gm, member(gm, "Jean Claude"));
    const sheet = gm.getByRole("dialog");
    await expect(sheet).toContainText("Initiative +4");
    await expect(sheet).toContainText("DEX");
    await sheet.getByRole("button", { name: "Fermer" }).click();
    await expect(gm.getByLabel("Message")).toHaveValue("");

    await member(owner, "Jean Claude").click({ button: "right" });
    await expect(owner.getByRole("dialog")).toContainText("Thorin Écu");
    await owner
      .getByRole("dialog")
      .getByRole("button", { name: "Fermer" })
      .click();

    // The GM's saves and NPCs never reach a plain player, not even in the response.
    const gmSeat = (await row(gm, "Marie Dupont"))!.seat_id;
    await gm.evaluate(
      async ([id, seat]) => {
        const csrf = document.cookie.match(/db_csrf=([^;]+)/)?.[1] ?? "";
        await fetch(`/api/v1/sessions/${id}/roster/${seat}`, {
          method: "PATCH",
          headers: {
            "Content-Type": "application/json",
            "X-CSRF-Token": csrf,
          },
          body: JSON.stringify({ saves: { str: 17 } }),
        });
      },
      [sessionId, gmSeat],
    );
    expect((await row(owner, "Marie Dupont"))?.saves?.str).toBe(17);
    const hidden = await row(player, "Marie Dupont");
    expect(hidden?.saves).toBeNull();
    expect(hidden?.npcs).toEqual([]);

    await openMembers(player);
    await member(player, "Marie Dupont").click({ button: "right" });
    await expect(player.getByRole("dialog")).toHaveCount(0);
    await player.getByLabel("Message").fill("");
  });

  test("admin: tabs, split view, transcript flow, pause and resume", async () => {
    await expect(gm.locator(".lc-tabs")).toHaveCount(0);
    await expect(player.locator(".lc-tabs")).toHaveCount(0);
    const tab = (name: string) => owner.getByRole("tab", { name });
    await tab("Transcription brute").click();
    const lines = owner.locator(".lc-transcript").first().locator(".lc-msg");
    await expect(lines.first()).toContainText("[DÉMO]", { timeout: 25000 });
    await tab("Transcription corrigée").click();
    await expect(owner.locator(".lc-transcript")).toHaveCount(1);
    await tab("Chat").click();
    await owner.getByRole("button", { name: "Côte à côte" }).click();
    await expect(owner.locator(".lc-pane")).toHaveCount(3);
    const before = await lines.count();
    await expect
      .poll(() => lines.count(), { timeout: 25000 })
      .toBeGreaterThan(before);
    await owner.getByRole("button", { name: "Côte à côte" }).click();

    await owner.getByRole("button", { name: "Pause" }).click();
    // The owner's own status, right after the action, however many events follow it.
    await expect(owner.locator(".lc-status")).toContainText("En pause", {
      timeout: 3000,
    });
    await expect(gm.locator(".lc-status")).toContainText("En pause");
    await owner.getByRole("button", { name: "Reprendre" }).click();
    await expect(owner.locator(".lc-status")).toContainText("En direct", {
      timeout: 3000,
    });
    await expect(gm.getByRole("button", { name: MIC_ON })).toBeVisible({
      timeout: 12000,
    });
  });

  test("+ Ajouter un joueur keeps the running microphone and the identity", async () => {
    await micOf(owner, "Marie Dupont").toBe("on");
    const before = (await audioSockets(gm)).length;
    await openMembers(gm);
    await gm.getByRole("button", { name: "+ Ajouter un joueur" }).click();
    const added = gm.getByRole("dialog", { name: "Ajouter un joueur" });
    await added.getByRole("tab", { name: "Nouveau" }).click();
    await fillPersona(added, { player: "Sophie Martin", character: "Lyra" });
    await recordVoice(added);
    await expect(added).toBeHidden();
    await expect(gm.getByRole("button", { name: MIC_ON })).toBeVisible();
    expect((await audioSockets(gm)).length).toBe(before);
    expect(await identity(gm)).toBe("Marie Dupont");
    const sophie = await row(owner, "Sophie Martin");
    expect(sophie?.voice_ready).toBe(true);
    expect(sophie?.mic).toBe("on");

    // An existing persona, voice known: nothing to record.
    const sockets = (await audioSockets(second)).length;
    await openMembers(second);
    await second.getByRole("button", { name: "+ Ajouter un joueur" }).click();
    const existing = second.getByRole("dialog", { name: "Ajouter un joueur" });
    await existing.locator(".seat-choice", { hasText: "Sophie" }).click();
    await expect(existing).toBeHidden();
    await expect(second.getByRole("button", { name: MIC_ON })).toBeVisible();
    expect((await audioSockets(second)).length).toBe(sockets);
    expect(await identity(second)).toBe("Jean Claude");
  });

  test("Je joue aussi seats the owner, and leaving stops every microphone", async () => {
    const box = owner.getByLabel("Je joue aussi");
    await box.click();
    const self = owner.getByRole("dialog", { name: "Je joue aussi" });
    await self.getByRole("tab", { name: "Nouveau" }).click();
    await expect(self.getByText("Joueur : Robin Owner")).toBeVisible();
    await fillPersona(self, { character: "Arwen", bonus: "2" });
    await recordVoice(self);
    await expect(self).toBeHidden();
    await expect(box).toBeChecked();
    await expect(admin.getByLabel("Je joue aussi")).toBeChecked({
      timeout: 8000,
    });
    await owner.getByRole("button", { name: MIC_OFF }).click();
    await expect(owner.getByRole("button", { name: MIC_ON })).toBeVisible({
      timeout: 12000,
    });
    await admin.getByRole("button", { name: MIC_OFF }).click();
    await expect(admin.getByRole("button", { name: MIC_ON })).toBeVisible({
      timeout: 12000,
    });
    await micOf(gm, "Robin Owner").toBe("on");

    await box.click();
    await expect(box).not.toBeChecked();
    for (const page of [owner, admin])
      await expect(page.getByRole("button", { name: MIC_OFF })).toHaveAttribute(
        "title",
        /attribuée à personne/,
      );
    await micOf(gm, "Robin Owner").toBe("off");
    const left = await row(gm, "Robin Owner");
    expect(left?.voice_ready).toBe(true);
    for (const page of [owner, admin]) {
      const log = await audioSockets(page);
      expect(log[log.length - 1][0]).toBe("close");
    }
  });

  test("the page never scrolls, only the message list does", async () => {
    await say(gm, "x".repeat(300));
    await expect(chat(owner)).toContainText("xxxx");
    await owner.setViewportSize(DESKTOP);
    for (const [page, size] of [
      [owner, DESKTOP],
      [owner, PHONE],
      [gm, PHONE],
    ] as const) {
      await page.setViewportSize(size);
      await page.waitForTimeout(300);
      const layout = await page.evaluate(() => {
        const root = document.documentElement;
        const scrolled = [...document.querySelectorAll<HTMLElement>("*")]
          .filter(
            (element) =>
              ["auto", "scroll"].includes(
                getComputedStyle(element).overflowY,
              ) &&
              element.clientHeight > 0 &&
              element.scrollHeight > element.clientHeight + 1,
          )
          .map((element) => element.className);
        window.scrollTo(0, 500);
        const moved = window.scrollY;
        window.scrollTo(0, 0);
        return {
          page: root.scrollHeight - root.clientHeight,
          wide: root.scrollWidth - root.clientWidth,
          moved,
          scrolled,
          bottom: document.querySelector(".lc-form")!.getBoundingClientRect()
            .bottom,
        };
      });
      expect(layout.page).toBe(0);
      expect(layout.wide).toBe(0);
      expect(layout.moved).toBe(0);
      expect(layout.scrolled).toEqual(["lc-list"]);
      expect(layout.bottom).toBeLessThanOrEqual(size.height);
    }
    await owner.setViewportSize(DESKTOP);
  });

  test("a reload changes nothing: the game stays live, the microphone comes back", async () => {
    await expect(owner.locator(".lc-status")).toContainText("En direct");
    await micOf(owner, "Marie Dupont").toBe("on");
    await gm.reload();
    await expect(gm.locator(".lobby-chat")).toBeVisible();
    await expect(gm.getByRole("button", { name: MIC_ON })).toBeVisible({
      timeout: 15000,
    });
    await micOf(owner, "Marie Dupont").toBe("on");
    await expect(owner.locator(".lc-status")).toContainText("En direct");
  });

  test("Arrêter keeps the lobby open and Relancer goes on", async () => {
    let asked = "";
    owner.once("dialog", (dialog) => {
      asked = dialog.message();
      void dialog.accept();
    });
    await owner.getByRole("button", { name: "Arrêter" }).click();
    expect(asked).toContain("reste ouvert");
    for (const page of [owner, gm, player, second])
      await expect(page.locator(".lc-status")).toContainText("Arrêtée", {
        timeout: 45000,
      });
    await expect(gm.locator(".lc-mic")).toHaveCount(0);
    await micOf(owner, "Marie Dupont").toBe("off");
    await expect(gm.locator(".lc-notice")).toContainText(
      "l’organisateur peut la relancer",
    );
    await say(gm, "encore là");
    await expect(chat(owner)).toContainText("encore là");
    await expect(player.getByRole("button", { name: "Relancer" })).toHaveCount(
      0,
    );

    await owner.getByRole("button", { name: "Relancer" }).click();
    for (const page of [owner, gm, player, second])
      await expect(page.locator(".lc-status")).toContainText("En direct", {
        timeout: 20000,
      });
    await micOf(owner, "Marie Dupont").toBe("on");
    await expect(chat(gm)).toContainText("encore là");
  });
});
