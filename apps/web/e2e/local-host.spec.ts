import { test, expect } from "@playwright/test";

test("MJ pairs a local host, browser audio reaches it, assistant and revocation work", async ({
  page,
  browser,
}) => {
  const hostURL = process.env.DUNGEONBOT_HOST_TEST_URL;
  test.skip(!hostURL, "Requires the isolated host E2E harness");
  await page.goto("/");
  await page
    .getByRole("button", { name: "Créer un compte", exact: true })
    .click();
  await page.getByLabel("Votre pseudo").fill("MJ local");
  await page
    .getByLabel("E-mail", { exact: true })
    .fill(`local-host-${Date.now()}@example.org`);
  await page
    .getByLabel("Mot de passe", { exact: true })
    .fill("Une-passphrase-de-test-123");
  await page
    .getByRole("button", { name: "Créer mon compte", exact: true })
    .click();
  await page
    .getByLabel("Nom de la campagne", { exact: true })
    .fill("Table locale");
  await page
    .getByRole("button", { name: "Créer la campagne", exact: true })
    .click();
  await page.getByLabel("Titre", { exact: true }).fill("Le PC du MJ");
  await page
    .getByRole("button", { name: "Créer le lobby", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Créer un lien d’appairage", exact: true })
    .click();
  const pairing = await page
    .getByLabel("Lien temporaire", { exact: false })
    .inputValue();
  const host = await browser.newPage();
  await host.goto(hostURL!);
  await expect(host.getByText("DÉMONSTRATION", { exact: false })).toBeVisible();
  await expect(
    host.getByRole("button", { name: "Valider et connecter ce PC" }),
  ).toBeEnabled();
  await host.getByLabel("Lien d’appairage du lobby").fill(pairing);
  await host
    .getByRole("button", { name: "Valider et connecter ce PC" })
    .click();
  await expect(
    host.getByText("Connecté au lobby", { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByText("PC connecté · pile IA prête", { exact: true }),
  ).toBeVisible({ timeout: 15000 });
  await page.getByRole("checkbox", { name: /J'accepte la capture/ }).check();
  await page
    .getByRole("button", {
      name: "Autoriser et tester mon microphone",
      exact: true,
    })
    .click();
  await expect(page.locator(".record-bar")).toContainText("Microphone prêt", {
    timeout: 15000,
  });
  await page
    .getByRole("button", { name: "Préparer le démarrage", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Démarrer la partie", exact: true })
    .click();
  await expect(page.getByText("CAPTURE EN COURS", { exact: true })).toBeVisible(
    { timeout: 20000 },
  );
  await expect(
    page.getByText("[DÉMO] Je tente", { exact: true }).first(),
  ).toBeVisible({ timeout: 15000 });
  await page
    .getByRole("button", { name: "Couper / réactiver mon micro", exact: true })
    .click();
  await expect(
    page
      .getByText("[DÉMO] Je tente de crocheter la serrure.", { exact: true })
      .first(),
  ).toBeVisible({ timeout: 30000 });
  await page
    .getByRole("button", { name: "Résumer la situation", exact: true })
    .click();
  await expect(
    page.getByText("[DÉMO] Réponse synthétique de l’assistant MJ.", {
      exact: false,
    }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Révoquer l’accès de ce PC", exact: true })
    .click();
  await expect(
    page.getByText("PC hôte déconnecté · capture indisponible", {
      exact: true,
    }),
  ).toBeVisible();
  await host.close();
});
