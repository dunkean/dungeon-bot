import { test, expect } from "@playwright/test";

test("personal export and password-confirmed account erasure", async ({
  page,
}) => {
  await page.goto("/");
  await page
    .getByRole("button", { name: "Créer un compte", exact: true })
    .click();
  await page.getByLabel("Votre pseudo").fill("Compte à effacer");
  await page
    .getByLabel("E-mail", { exact: true })
    .fill(`erase-${Date.now()}@example.org`);
  await page
    .getByLabel("Mot de passe", { exact: true })
    .fill("Passphrase-private-test-123");
  await page
    .getByRole("button", { name: "Créer mon compte", exact: true })
    .click();
  await expect(
    page.getByLabel("Nom de la campagne", { exact: true }),
  ).toBeVisible();
  await page.getByRole("link", { name: "Ma voix", exact: true }).click();
  const [download] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("link", { name: "Télécharger mes données" }).click(),
  ]);
  expect(download.suggestedFilename()).toBe("dungeonbot-personal-data.json");
  const exported = await (await page.request.get("/api/v1/me/export")).json();
  expect(exported.person.display_name).toBe("Compte à effacer");
  expect(JSON.stringify(exported)).not.toContain("password_hash");
  const otherTab = await page.context().newPage();
  await otherTab.goto("/profile");
  await expect(otherTab.getByLabel("Pseudo", { exact: true })).toHaveValue(
    "Compte à effacer",
  );
  await page.getByLabel("Mot de passe actuel").fill("incorrect");
  await page
    .getByLabel("Pour confirmer l'effacement définitif, tapez SUPPRIMER")
    .fill("SUPPRIMER");
  await page
    .getByRole("button", { name: "Effacer définitivement mes données" })
    .click();
  await expect(page.getByRole("alert")).toContainText("Mot de passe incorrect");
  await page
    .getByLabel("Mot de passe actuel")
    .fill("Passphrase-private-test-123");
  await page
    .getByRole("button", { name: "Effacer définitivement mes données" })
    .click();
  await expect(
    page.getByRole("button", { name: "Créer un compte", exact: true }),
  ).toBeVisible();
  expect((await page.request.get("/api/v1/me")).status()).toBe(401);
  await expect(
    otherTab.getByRole("button", { name: "Créer un compte", exact: true }),
  ).toBeVisible();
  await otherTab.close();
});

test("leaving enrollment stops capture and discards the unfinished take", async ({
  page,
}) => {
  await page.addInitScript(() => {
    const original = navigator.mediaDevices.getUserMedia.bind(
      navigator.mediaDevices,
    );
    navigator.mediaDevices.getUserMedia = async (constraints) => {
      const media = await original(constraints);
      (
        window as unknown as { __enrollmentMedia: MediaStream }
      ).__enrollmentMedia = media;
      return media;
    };
  });
  await page.goto("/");
  await page
    .getByRole("button", { name: "Créer un compte", exact: true })
    .click();
  await page.getByLabel("Votre pseudo").fill("Prise annulée");
  await page
    .getByLabel("E-mail", { exact: true })
    .fill(`cancel-${Date.now()}@example.org`);
  await page
    .getByLabel("Mot de passe", { exact: true })
    .fill("Passphrase-cancel-test-123");
  await page
    .getByRole("button", { name: "Créer mon compte", exact: true })
    .click();
  await expect(
    page.getByLabel("Nom de la campagne", { exact: true }),
  ).toBeVisible();
  await page.getByRole("link", { name: "Ma voix", exact: true }).click();
  await page
    .getByRole("checkbox", { name: /création d'une empreinte biométrique/ })
    .check();
  await page
    .getByRole("button", { name: "Commencer un enrôlement", exact: true })
    .click();
  let uploads = 0;
  page.on("request", (request) => {
    if (/\/enroll\/[^/]+\/takes$/.test(request.url())) uploads++;
  });
  await page
    .getByRole("button", { name: "Enregistrer une prise de 10 s", exact: true })
    .click();
  await expect(
    page.getByRole("button", { name: "Terminer la prise", exact: true }),
  ).toBeVisible();
  await page.getByRole("link", { name: "Campagnes", exact: true }).click();
  await expect
    .poll(async () =>
      page.evaluate(() =>
        (
          window as unknown as { __enrollmentMedia: MediaStream }
        ).__enrollmentMedia
          .getTracks()
          .every((track) => track.readyState === "ended"),
      ),
    )
    .toBe(true);
  expect(uploads).toBe(0);
});
