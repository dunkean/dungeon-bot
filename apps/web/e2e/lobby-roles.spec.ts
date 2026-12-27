import type { Page } from "@playwright/test";
import { expect, openTab, test } from "./fixtures";
import { mkdir } from "node:fs/promises";

async function call(page: Page, route: string, method = "POST", data = {}) {
  const cookies = await page.context().cookies();
  return page.request.fetch(`/api/v1${route}`, {
    method,
    data,
    headers: {
      Origin: new URL(page.url()).origin,
      "X-CSRF-Token":
        cookies.find((cookie) => cookie.name === "db_csrf")?.value || "",
    },
  });
}

test("tablet GM delegates to a player provider without giving GM permissions", async ({
  page,
  browser,
}) => {
  const hostURL = process.env.DUNGEONBOT_HOST_TEST_URL;
  test.skip(!hostURL, "Requires the isolated local-host harness");
  test.setTimeout(90000);
  await page.setViewportSize({ width: 820, height: 1180 });
  await page.context().clearPermissions();
  await page.goto("/");
  const email = `tablet-gm-${Date.now()}@example.org`;
  expect(
    (
      await call(page, "/auth/register", "POST", {
        email,
        password: "A-test-passphrase-123",
        display_name: "MJ tablette",
      })
    ).ok(),
  ).toBe(true);
  const campaign = await (
    await call(page, "/campaigns", "POST", {
      name: "MJ et calcul indépendants",
    })
  ).json();
  const session = await (
    await call(page, `/campaigns/${campaign.id}/sessions`, "POST", {
      title: "Tablette MJ · PC du joueur",
    })
  ).json();
  const base = `/sessions/${session.id}`;
  const invite = await (await call(page, base + "/invite")).json();
  const providerContext = await browser.newContext({
    baseURL: process.env.DUNGEONBOT_TEST_URL,
    permissions: ["microphone"],
  });
  const provider = await providerContext.newPage();
  const host = await browser.newPage();
  try {
    await provider.goto("/");
    expect(
      (
        await call(provider, "/auth/register", "POST", {
          email: `player-gpu-${Date.now()}@example.org`,
          password: "A-test-passphrase-123",
          display_name: "Joueur GPU",
        })
      ).ok(),
    ).toBe(true);
    const joined = await (
      await call(provider, "/invitations/redeem", "POST", {
        token: invite.token,
        display_name: "Joueur GPU",
      })
    ).json();
    await page.goto(base);
    await page
      .getByRole("checkbox", {
        name: "Fournisseur de calcul pour Joueur GPU",
        exact: true,
      })
      .check();
    await provider.goto(base);
    await expect(
      provider.getByRole("button", {
        name: "Créer un lien d’appairage",
        exact: true,
      }),
    ).toBeVisible();
    await expect(
      provider.getByRole("button", {
        name: "Préparer le démarrage",
        exact: true,
      }),
    ).toHaveCount(0);
    await expect(
      provider.getByRole("button", {
        name: "Résumer la situation",
        exact: true,
      }),
    ).toHaveCount(0);
    expect((await call(provider, base + "/start")).status()).toBe(403);
    expect(
      (
        await call(
          provider,
          base + `/participants/${joined.participant_id}`,
          "PATCH",
          { role: "co_gm" },
        )
      ).status(),
    ).toBe(403);
    await provider
      .getByRole("button", { name: "Créer un lien d’appairage", exact: true })
      .click();
    const link = await provider
      .getByLabel("Lien temporaire", { exact: false })
      .inputValue();
    await host.goto(hostURL!);
    await expect(
      host.getByRole("button", { name: "Valider et connecter ce PC" }),
    ).toBeEnabled();
    await host.getByLabel("Lien d’appairage du lobby").fill(link);
    await host
      .getByRole("button", { name: "Valider et connecter ce PC" })
      .click();
    await expect(
      provider.getByText("PC connecté · pile IA prête", { exact: true }),
    ).toBeVisible({ timeout: 15000 });
    await provider.bringToFront();
    await provider
      .getByRole("checkbox", { name: /J'accepte la capture/ })
      .check();
    await provider
      .getByRole("button", {
        name: "Autoriser et tester mon microphone",
        exact: true,
      })
      .click();
    await expect(provider.locator(".record-bar")).toContainText(
      "Microphone prêt",
    );
    // The GM has no prepared device and never grants microphone permission.
    // "Microphone prêt" shows as soon as the browser grants it, just before the API knows the device.
    await expect
      .poll(async () =>
        (await (await call(page, base, "GET")).json()).devices.map(
          (device: { owner_participant_id: string }) =>
            device.owner_participant_id,
        ),
      )
      .toEqual([joined.participant_id]);
    await page
      .getByRole("button", { name: "Préparer le démarrage", exact: true })
      .click();
    await page
      .getByRole("button", { name: "Démarrer la partie", exact: true })
      .click();
    await provider.bringToFront();
    await expect(provider.locator(".record-bar")).toContainText(
      "CAPTURE EN COURS",
      { timeout: 20000 },
    );
    await openTab(page, "En partie");
    await expect(page.locator(".utterance.partial").first()).toBeVisible({
      timeout: 20000,
    });
    await openTab(page, "La table");
    await expect(
      page.getByRole("button", { name: "Résumer la situation", exact: true }),
    ).toBeVisible();
    await expect(
      provider.getByRole("button", {
        name: "Résumer la situation",
        exact: true,
      }),
    ).toHaveCount(0);
    await mkdir("../../data/local-host", { recursive: true });
    for (const [target, name] of [
      [page, "gm-tablet"],
      [provider, "player-provider"],
    ] as const) {
      expect(
        await target.evaluate(
          () => document.documentElement.scrollWidth > innerWidth,
        ),
      ).toBe(false);
      await target.screenshot({
        path: `../../data/local-host/${name}.png`,
        fullPage: true,
      });
    }
    await page
      .getByRole("checkbox", {
        name: "Fournisseur de calcul pour Joueur GPU",
        exact: true,
      })
      .uncheck();
    await expect(
      page.getByText("PC hôte déconnecté · capture indisponible", {
        exact: true,
      }),
    ).toBeVisible({ timeout: 15000 });
    await expect(
      provider.getByRole("button", {
        name: "Appairer ou remplacer le PC de calcul",
        exact: true,
      }),
    ).toHaveCount(0);
  } finally {
    await host.close();
    await providerContext.close();
  }
});
