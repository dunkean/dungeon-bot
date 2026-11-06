import { test, expect } from "@playwright/test";
import { mkdir } from "node:fs/promises";
import path from "node:path";

test("a shared short link and QR admit players directly into voice setup", async ({
  page,
  browser,
}) => {
  test.setTimeout(90000);
  await page.goto("/");
  const origin = new URL(page.url()).origin;
  const register = await page.request.post("/api/v1/auth/register", {
    headers: { Origin: origin },
    data: {
      email: `invite-${Date.now()}@example.org`,
      password: "Invitation-browser-fixture-123",
      display_name: "MD invitations",
    },
  });
  expect(register.status()).toBe(201);
  const csrf = (await page.context().cookies()).find(
    (cookie) => cookie.name === "db_csrf",
  )!.value;
  const headers = { Origin: origin, "X-CSRF-Token": csrf };
  const campaign = await page.request.post("/api/v1/campaigns", {
    headers,
    data: { name: "La table ouverte" },
  });
  expect(campaign.status()).toBe(201);
  const session = await page.request.post(
    `/api/v1/campaigns/${(await campaign.json()).id}/sessions`,
    {
      headers,
      data: { title: "Les joueurs arrivent" },
    },
  );
  expect(session.status()).toBe(201);
  const sessionId = (await session.json()).id;
  await page.goto(`/sessions/${sessionId}`);
  await page
    .getByRole("button", { name: "Inviter des joueurs", exact: true })
    .click();
  const dialog = page.getByRole("dialog", { name: "Inviter à votre table" });
  await dialog.getByLabel("Nombre de joueurs").fill("2");
  await dialog
    .getByRole("button", { name: "Générer le lien d’invitation" })
    .click();
  const link = await dialog.getByLabel("Lien court du lobby").inputValue();
  expect(link).toMatch(/\/j#[A-Za-z0-9_-]{20}$/);
  await expect(dialog.locator("svg")).toBeVisible();
  await expect(dialog.getByRole("status")).toContainText("2 inscriptions");

  const output = process.env.DUNGEONBOT_INVITE_OUTPUT;
  if (output) {
    await mkdir(output, { recursive: true });
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.screenshot({
      path: path.join(output, "invitation-desktop.png"),
    });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: path.join(output, "invitation-mobile.png") });
    expect(
      await dialog.evaluate(
        (element) => element.scrollWidth <= element.clientWidth + 1,
      ),
    ).toBe(true);
  }

  const contexts = [];
  try {
    for (const name of ["Alice", "Bob"]) {
      const context = await browser.newContext({
        ignoreHTTPSErrors: true,
        viewport: { width: 390, height: 844 },
      });
      contexts.push(context);
      const guest = await context.newPage();
      await guest.goto(link);
      await expect(guest.getByLabel("E-mail", { exact: true })).toHaveCount(0);
      await guest.getByLabel("Votre pseudo", { exact: true }).fill(name);
      await guest
        .getByRole("button", { name: "Rejoindre et choisir mes consentements" })
        .click();
      await expect(
        guest.getByRole("heading", {
          name: "Les joueurs arrivent",
          exact: true,
        }),
      ).toBeVisible();
      await expect(
        guest.getByRole("region", { name: "Préparer ma participation" }),
      ).toBeVisible();
      await expect(
        guest.getByRole("checkbox", {
          name: /J'accepte la capture et la transcription/,
        }),
      ).not.toBeChecked();
      await expect(
        guest.getByRole("button", {
          name: "Autoriser et tester mon microphone",
          exact: true,
        }),
      ).toBeVisible();
      const me = await (await guest.request.get("/api/v1/me")).json();
      expect(me.user_id).toBeNull();
      await guest
        .getByRole("link", { name: "Configurer ma voix (facultatif)" })
        .click();
      await expect(
        guest.getByRole("heading", {
          name: "Ma voix et mes données",
          exact: true,
        }),
      ).toBeVisible();
    }
    const context = await browser.newContext({ ignoreHTTPSErrors: true });
    contexts.push(context);
    const third = await context.newPage();
    // Existing /join links continue to work with the same invitation token.
    await third.goto(link.replace("/j#", "/join#"));
    await third.getByLabel("Votre pseudo", { exact: true }).fill("Charlie");
    await third
      .getByRole("button", { name: "Rejoindre et choisir mes consentements" })
      .click();
    await expect(third.getByRole("alert")).toContainText(
      "Invitation expirée, utilisée ou révoquée",
    );
    await dialog.getByRole("button", { name: "Désactiver ce lien" }).click();
    await expect(
      dialog.getByRole("button", { name: "Générer le lien d’invitation" }),
    ).toBeVisible();
    const invitations = await (
      await page.request.get(`/api/v1/sessions/${sessionId}/invitations`)
    ).json();
    expect(invitations[0]).toMatchObject({
      uses: 2,
      max_uses: 2,
      revoked: true,
    });
  } finally {
    for (const context of contexts) await context.close();
  }
});
