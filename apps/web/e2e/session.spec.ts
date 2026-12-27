import { createCampaign, expect, openTab, test } from "./fixtures";

test("real browser PCM reaches demo worker; guest, revision, correction, replay and export", async ({
  page,
  browser,
}) => {
  await page.addInitScript(() => {
    const Original = window.AudioContext;
    window.AudioContext = class extends Original {
      constructor(options?: AudioContextOptions) {
        super(options);
        (window as unknown as { __capture: AudioContext }).__capture = this;
      }
    };
  });
  const email = `mj-${Date.now()}@example.org`;
  await page.goto("/");
  await page
    .getByRole("button", { name: "Créer un compte", exact: true })
    .click();
  await page.getByLabel("Votre pseudo").fill("MJ Test");
  await page.getByLabel("E-mail", { exact: true }).fill(email);
  await page
    .getByLabel("Mot de passe", { exact: true })
    .fill("Une-passphrase-de-test-123");
  await page
    .getByRole("button", { name: "Créer mon compte", exact: true })
    .click();
  await createCampaign(page, "La tour de test");
  await page.getByLabel("Titre", { exact: true }).fill("La porte secrète");
  await page
    .getByRole("button", { name: "Créer le lobby", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "La porte secrète", exact: true }),
  ).toBeVisible();
  const sessionURL = page.url();
  await page
    .getByRole("button", {
      name: "Inviter des joueurs",
      exact: true,
    })
    .click();
  const dialog = page.getByRole("dialog", { name: "Inviter à votre table" });
  await dialog.getByLabel("Nombre de joueurs").fill("1");
  await dialog
    .getByRole("button", { name: "Générer le lien d’invitation" })
    .click();
  const url = await dialog.getByLabel("Lien court du lobby").inputValue();
  await dialog.getByRole("button", { name: "Fermer l’invitation" }).click();
  const guestContext = await browser.newContext();
  const guest = await guestContext.newPage();
  await guest.goto(url!);
  await guest.getByLabel("Votre pseudo", { exact: true }).fill("Invité Test");
  await guest.getByLabel("Votre personnage (facultatif)").fill("Lyr");
  await guest
    .getByRole("button", { name: "Rejoindre et choisir mes consentements" })
    .click();
  await expect(
    guest.getByRole("heading", { name: "La porte secrète", exact: true }),
  ).toBeVisible();
  await guest.getByRole("checkbox", { name: /J'accepte la capture/ }).check();
  await page.getByRole("checkbox", { name: /J'accepte la capture/ }).check();
  await expect(
    page.locator(".person-row strong").filter({ hasText: "Invité Test" }),
  ).toBeVisible();
  await page
    .getByRole("checkbox", { name: "Audible derrière mon micro" })
    .check();
  await page
    .getByRole("button", {
      name: "Autoriser et tester mon microphone",
      exact: true,
    })
    .click();
  await expect(page.getByRole("status")).toContainText("Microphone prêt");
  await page
    .getByRole("button", { name: "Préparer le démarrage", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Démarrer la partie", exact: true })
    .click();
  await expect(page.getByRole("status")).toContainText("CAPTURE EN COURS", {
    timeout: 20000,
  });
  await page.evaluate(async () => {
    await (
      window as unknown as { __capture: AudioContext }
    ).__capture.suspend();
  });
  await expect(page.getByRole("status")).toContainText("Capture suspendue");
  await page.waitForTimeout(400);
  await page
    .getByRole("button", { name: "Reprendre le micro suspendu" })
    .click();
  await expect(page.getByRole("status")).toContainText("CAPTURE EN COURS");
  await page.waitForTimeout(10500); // Periodic NTP/anchor update must keep the stream connected.
  await expect(page.getByRole("status")).toContainText("CAPTURE EN COURS");
  await openTab(page, "En partie");
  await expect(
    page
      .locator(".utterance")
      .filter({ hasText: "[DÉMO] Je tente de crocheter la serrure." })
      .first(),
  ).toBeVisible({ timeout: 30000 });
  await page
    .locator(".utterance")
    .filter({ hasText: "[DÉMO] Je tente de crocheter la serrure." })
    .first()
    .getByText("⋯", { exact: true })
    .click();
  await page
    .locator(".utterance")
    .filter({ hasText: "[DÉMO] Je tente de crocheter la serrure." })
    .first()
    .getByRole("button", { name: "Corriger", exact: true })
    .click();
  await page
    .getByLabel("Texte", { exact: true })
    .fill("Je crochette la porte de la tour.");
  await page
    .getByRole("button", { name: "Enregistrer la correction", exact: true })
    .click();
  await expect(
    page
      .locator(".utterance")
      .filter({ hasText: "Je crochette la porte de la tour." }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Mettre en pause", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Reprendre la partie", exact: true })
    .click();
  await openTab(page, "La table");
  await expect(page.getByRole("status")).toContainText("CAPTURE EN COURS");
  const sessionPath = new URL(sessionURL).pathname.replace(
    "/sessions/",
    "/api/v1/sessions/",
  );
  const before = (await (await page.request.get(sessionPath)).json()).devices
    .length;
  await page.reload();
  await expect(
    page
      .locator(".utterance")
      .filter({ hasText: "Je crochette la porte de la tour." }),
  ).toBeVisible();
  // During a live game the microphone comes back by itself, on the same device.
  await openTab(page, "La table");
  await expect(page.getByRole("status")).toContainText("CAPTURE EN COURS");
  expect(
    (await (await page.request.get(sessionPath)).json()).devices.length,
  ).toBe(before);
  const response = await page.request.get(
    new URL(sessionURL).pathname.replace("/sessions/", "/api/v1/sessions/") +
      "/export?format=json",
  );
  expect(response.status()).toBe(200);
  expect(JSON.stringify(await response.json())).toContain(
    "Je crochette la porte de la tour.",
  );
  await expect(
    guest.getByRole("button", { name: "Démarrer la partie", exact: true }),
  ).toHaveCount(0);
  await guest.goto("/profile");
  await guest
    .getByLabel("Pour confirmer l'effacement définitif, tapez SUPPRIMER")
    .fill("SUPPRIMER");
  await guest
    .getByRole("button", { name: "Effacer définitivement mes données" })
    .click();
  await expect(
    guest.getByRole("button", { name: "Créer un compte", exact: true }),
  ).toBeVisible();
  await expect(
    page
      .locator(".utterance")
      .filter({ hasText: "Je crochette la porte de la tour." }),
  ).toHaveCount(0);
  await expect(page.locator(".utterance")).toHaveCount(0);
  await page
    .getByRole("button", {
      name: "Autoriser et tester mon microphone",
      exact: true,
    })
    .click();
  await expect(page.getByRole("status")).toContainText("CAPTURE EN COURS");
  page.once("dialog", (dialog) => void dialog.accept());
  await page.getByRole("button", { name: "Arrêter", exact: true }).click();
  await expect(page.locator(".hero-kicker")).toHaveText("Arrêtée");
  await guestContext.close();
});
