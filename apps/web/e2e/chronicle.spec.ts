import { expect, test } from "./fixtures";
import type { Session, Utterance } from "../src/api";

const session: Session = {
  id: "chronicle-preview",
  campaign_id: "campaign-preview",
  title: "La porte de l’auberge",
  status: "PAUSED",
  knowledge_base_id: null,
  knowledge_revision: null,
  last_seq: 0,
  version: 1,
  settings: {
    retain_audio: false,
    remote_llm_opt_in: false,
    audio_retention_days: 7,
    transcript_retention_days: null,
  },
  participants: ["Marion", "Théo", "Léa"].map((name, i) => ({
    participant_id: `participant-${i}`,
    person: { id: `person-${i}`, display_name: name, is_ephemeral: false },
    role: i === 0 ? "gm" : "player",
    roles: i === 0 ? ["gm"] : ["player"],
    gm_from_campaign: i === 0,
    is_player: i !== 0,
    is_compute_provider: false,
    character_id: i === 1 ? "character-1" : null,
    character_name: i === 1 ? "Eldrin" : null,
    voice_enrolled: false,
    capture_consent: false,
  })),
  devices: [],
  characters: [{ id: "character-1", name: "Eldrin" }],
  own_participant_id: "participant-0",
  can_manage: true,
  can_supply_compute: true,
  started_at: null,
};
const lines = [
  "La pluie redouble. Une lumière filtre sous la porte de l’auberge.",
  "J’écoute à la porte avant d’entrer.",
  "Je surveille la ruelle, au cas où quelqu’un nous aurait suivis.",
  "Fais un jet de perception.",
  "Dix-sept, avec mon bonus.",
  "Tu distingues deux voix. Elles parlent d’un départ avant l’aube.",
  "On passe par derrière ?",
  "Attends, je vérifie mon équipement.",
];
const rows: Utterance[] = Array.from({ length: 24 }, (_, i) => ({
  utterance_id: `reply-${i}`,
  session_id: session.id,
  start_ms: i * 12000,
  end_ms: i * 12000 + 5000,
  person_id: `person-${i % 3}`,
  character_id: i % 3 === 1 ? "character-1" : null,
  status: i === 23 ? "PARTIAL" : i === 22 ? "HUMAN_CORRECTED" : "FINAL_ASR",
  revision: 1,
  text: lines[i % lines.length],
  raw_text: lines[i % lines.length],
  category: i % 3 === 0 ? "GM_NARRATION" : "IN_CHARACTER",
  overlap: i === 20,
  speaker_confidence: 0.9,
  needs_review: i === 20,
  model_id: "browser-fixture",
  timing_precision: "segment",
  primary_stream_id: null,
  superseded_by: null,
  sources: [],
}));

test("compact conversation keeps details and correction accessible on desktop and mobile", async ({
  page,
}) => {
  const errors: string[] = [];
  let snapshotRows = rows;
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname.replace("/api/v1", "");
    let body: unknown = [];
    if (path === "/me")
      body = {
        user_id: "user-preview",
        email: "fixture@example.org",
        is_admin: false,
        person: session.participants[0].person,
      };
    if (path === `/sessions/${session.id}`) body = session;
    if (path.endsWith("/plugins"))
      body = { api_version: 1, version: 1, items: [] };
    if (path.endsWith("/seats")) body = { seats: [], link: null };
    if (path.endsWith("/context")) body = { context: "", previous: "" };
    if (path.endsWith("/compute")) body = { ready: false, mode: "demo" };
    if (path.endsWith("/snapshot"))
      body = {
        session_id: session.id,
        session_seq: 0,
        utterances: snapshotRows,
        older_cursor: null,
        total_visible: snapshotRows.length,
      };
    if (path.endsWith("/tickets")) body = { ticket: "browser-fixture" };
    if (path.endsWith("/revisions"))
      body = [{ revision: 1, text: lines[0], source_type: "ASR" }];
    await route.fulfill({ json: body });
  });
  await page.routeWebSocket("**/ws/v1/**", (socket) => {
    socket.send(JSON.stringify({ type: "heartbeat" }));
  });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto(`/sessions/${session.id}`);
  await expect(page.locator(".utterance")).toHaveCount(24);
  const first = page.locator(".utterance").first();
  await expect(first.getByText(lines[0], { exact: false })).toBeVisible();
  // Real text, names and timestamps share a baseline; short replies fit one line.
  const height = await page
    .locator(".utterance")
    .nth(1)
    .evaluate((el) => el.getBoundingClientRect().height);
  expect(height).toBeLessThan(45);
  await expect(page.getByText("Finale", { exact: true })).toHaveCount(0);
  const menu = first.locator(".utterance-tools > summary");
  await menu.focus();
  await page.keyboard.press("Enter");
  await first.getByRole("button", { name: "Voir les révisions" }).click();
  await expect(first.locator(".utterance-audit")).toContainText(lines[0]);
  await first.getByRole("button", { name: "Corriger", exact: true }).click();
  await expect(
    page.getByRole("dialog", { name: "Corriger la réplique" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Annuler", exact: true }).click();
  await menu.click();
  await page.locator(".transcript").scrollIntoViewIfNeeded();
  if (process.env.DUNGEONBOT_CHRONICLE_OUTPUT) {
    await page.screenshot({
      path: `${process.env.DUNGEONBOT_CHRONICLE_OUTPUT}/desktop.png`,
    });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator(".transcript").scrollIntoViewIfNeeded();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth + 1,
    ),
  ).toBe(true);
  expect(
    await first.evaluate((el) => el.scrollWidth <= el.clientWidth + 1),
  ).toBe(true);
  await menu.click();
  await first.getByRole("button", { name: "Corriger", exact: true }).click();
  await expect(
    page.getByRole("dialog", { name: "Corriger la réplique" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Annuler", exact: true }).click();
  await menu.click();
  if (process.env.DUNGEONBOT_CHRONICLE_OUTPUT) {
    await page.screenshot({
      path: `${process.env.DUNGEONBOT_CHRONICLE_OUTPUT}/mobile.png`,
    });
  }
  // Long conversations use measured virtual rows, including expanded sources.
  snapshotRows = Array.from({ length: 180 }, (_, i) => ({
    ...rows[i % rows.length],
    utterance_id: `long-reply-${i}`,
    start_ms: i * 12000,
    end_ms: i * 12000 + 5000,
  }));
  await page.reload();
  await expect(page.locator(".utterance").first()).toBeVisible();
  expect(await page.locator(".utterance").count()).toBeLessThan(180);
  await page.getByLabel("Suivre le direct", { exact: true }).check();
  await expect(page.locator(".utterance").last()).toContainText(
    lines[179 % lines.length],
  );
  await expect(page.locator(".utterance").last().locator("time")).toHaveText(
    "00:35:48",
  );
  await page.getByLabel("Suivre le direct", { exact: true }).uncheck();
  await page
    .getByRole("button", { name: "Lecture par pages (accessible)" })
    .click();
  await expect(page.locator(".utterance")).toHaveCount(50);
  await page
    .getByRole("button", { name: "Page suivante", exact: true })
    .click();
  await expect(page.locator(".utterance").first().locator("time")).toHaveText(
    "00:10:00",
  );
  expect(errors).toEqual([]);
});
