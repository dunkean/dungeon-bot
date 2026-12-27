// A name clicked in the list, then typing at once: on a slow phone the first keystrokes must not land in
// front of the tag and turn the whisper into a public message. Uses no audio, but the demo
// worker must be up: a seated player is asked for a voiceprint as soon as it is ready.
import type { Browser, Page } from "@playwright/test";
import { expect, test } from "./fixtures";

const baseURL = process.env.DUNGEONBOT_TEST_URL || "http://localhost:5173";
const ROUNDS = Number(process.env.WHISPER_ROUNDS || 15);

async function post(page: Page, route: string, data = {}) {
  const cookies = await page.context().cookies();
  const reply = await page.request.post(`/api/v1${route}`, {
    data,
    headers: {
      Origin: new URL(baseURL).origin,
      "X-CSRF-Token":
        cookies.find((cookie) => cookie.name === "db_csrf")?.value || "",
    },
  });
  expect(reply.ok(), await reply.text()).toBe(true);
  return reply.json();
}

async function seated(browser: Browser, token: string, player: string) {
  const context = await browser.newContext({
    baseURL,
    viewport: { width: 1400, height: 820 },
  });
  const page = await context.newPage();
  await page.goto("/");
  const peek = await post(page, "/seat-invite/peek", { token });
  await post(page, "/seat-invite/claim", { token, player });
  await page.goto(`/sessions/${peek.session_id}`);
  await expect(page.locator(".lobby-chat")).toBeVisible({ timeout: 30000 });
  await page
    .getByRole("dialog", { name: "Empreinte vocale" })
    .getByRole("button", { name: "Non, continuer sans empreinte" })
    .click({ timeout: 30000 });
  return page;
}

test("a name picked then typed at once stays a whisper", async ({
  browser,
}) => {
  test.setTimeout(240000);
  const owner = await (await browser.newContext({ baseURL })).newPage();
  await owner.goto("/");
  await post(owner, "/auth/register", {
    email: `whisper-race-${Date.now()}@example.org`,
    password: "A-test-passphrase-123",
    display_name: "Organisatrice",
  });
  const campaign = await post(owner, "/campaigns", { name: "Murmures" });
  const session = await post(owner, `/campaigns/${campaign.id}/sessions`, {
    title: "Soirée",
  });
  const link = await post(owner, `/sessions/${session.id}/seat-link`);
  const token = link.url.split("#")[1];
  const sender = await seated(browser, token, "Aline");
  const target = await seated(browser, token, "Bruno");
  const third = await seated(browser, token, "Chloé");
  const list = sender.locator(".lc-members .lc-member", { hasText: "Bruno" });
  await expect(list).toBeVisible({ timeout: 30000 });

  for (let round = 0; round < ROUNDS; round++) {
    // No wait on the field: this is exactly what a fast thumb does.
    await list.click();
    await sender.keyboard.type(`secret ${round}`);
    await sender.keyboard.press("Enter");
    await expect(sender.getByLabel("Message")).toHaveValue("", {
      timeout: 30000,
    });
  }
  const read = (page: Page) =>
    page.evaluate(
      async (id) =>
        (await (await fetch(`/api/v1/sessions/${id}/chat`)).json())
          .messages as { kind: string; body: string }[],
      session.id,
    );
  const seen = await read(third);
  expect(seen.filter((row) => row.body.includes("secret"))).toEqual([]);
  const received = (await read(target)).filter((row) =>
    row.body.includes("secret"),
  );
  expect(received.map((row) => row.kind)).toEqual(
    Array(ROUNDS).fill("whisper"),
  );
  expect(received.map((row) => row.body)).toEqual(
    Array.from({ length: ROUNDS }, (_, round) => `secret ${round}`),
  );
});
