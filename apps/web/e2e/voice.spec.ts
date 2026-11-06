import { test, expect } from "@playwright/test";

test("demo tone enrollment, transient personal test and own attribution dispute", async ({
  page,
}) => {
  test.setTimeout(90000);
  test.skip(
    process.env.DUNGEONBOT_REAL_ML === "1",
    "Separate real synthetic speech smoke validates model matching",
  );
  const password = "Passphrase-voice-demo-123";
  await page.goto("/");
  await page
    .getByRole("button", { name: "Créer un compte", exact: true })
    .click();
  await page.getByLabel("Votre pseudo").fill("Voix de test non parlée");
  await page
    .getByLabel("E-mail", { exact: true })
    .fill(`voice-${Date.now()}@example.org`);
  await page.getByLabel("Mot de passe", { exact: true }).fill(password);
  await page
    .getByRole("button", { name: "Créer mon compte", exact: true })
    .click();
  await expect(
    page.getByLabel("Nom de la campagne", { exact: true }),
  ).toBeVisible();
  const health = await (await page.request.get("/api/v1/health/gpu")).json();
  expect(health.models.embedding).toContain("DEMO");
  await page.getByRole("link", { name: "Ma voix", exact: true }).click();
  await page
    .getByRole("checkbox", { name: /création d'une empreinte biométrique/ })
    .check();
  await page
    .getByRole("button", { name: "Commencer un enrôlement", exact: true })
    .click();
  for (let take = 1; take <= 3; take++) {
    await page
      .getByRole("button", {
        name: "Enregistrer une prise de 10 s",
        exact: true,
      })
      .click();
    await expect(
      page.getByText(`${take} prise(s) envoyée(s)`, { exact: false }),
    ).toBeVisible({ timeout: 15000 });
  }
  await page
    .getByRole("button", { name: "Valider la qualité et créer mon empreinte" })
    .click();
  await expect(
    page.getByText("Profil enregistré", { exact: true }),
  ).toBeVisible({ timeout: 10000 });
  const profiles = await (
    await page.request.get("/api/v1/voice-profiles/me")
  ).json();
  expect(profiles).toHaveLength(1);
  expect(profiles[0].samples).toHaveLength(0);
  await page
    .getByRole("button", { name: "Tester ma voix pendant 10 s" })
    .click();
  await expect(
    page.getByRole("status").filter({ hasText: "Échantillon compatible" }),
  ).toBeVisible({ timeout: 15000 });
  await page.getByRole("link", { name: "Campagnes", exact: true }).click();
  await page
    .getByLabel("Nom de la campagne", { exact: true })
    .fill("Attribution à contester");
  await page
    .getByRole("button", { name: "Créer la campagne", exact: true })
    .click();
  await page
    .getByLabel("Titre", { exact: true })
    .fill("Journal de signalement");
  await page
    .getByRole("button", { name: "Créer le lobby", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Journal de signalement", exact: true }),
  ).toBeVisible();
  const path = new URL(page.url()).pathname.replace(
    "/sessions/",
    "/api/v1/sessions/",
  );
  await page.getByRole("checkbox", { name: /J'accepte la capture/ }).check();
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
  const report = page
    .getByRole("button", { name: "Ce n’est pas moi", exact: true })
    .first();
  await expect(report).toBeVisible({ timeout: 15000 });
  page.once("dialog", (dialog) => void dialog.accept());
  await page.getByRole("button", { name: "Arrêter", exact: true }).click();
  await expect(page.locator(".title-row>.badge")).toHaveText("Arrêtée");
  await report.click();
  await expect(
    page.getByText("Attribution contestée", { exact: true }),
  ).toBeVisible();
  const snapshot = await (await page.request.get(`${path}/snapshot`)).json();
  const disputed = snapshot.utterances.find(
    (row: { status: string; needs_review: boolean }) =>
      row.status === "HUMAN_CORRECTED" && row.needs_review,
  );
  expect(disputed.person_id).toBeNull();
  expect(disputed.text).toContain("[DÉMO]");
  const revisions = await (
    await page.request.get(
      `${path}/utterances/${disputed.utterance_id}/revisions`,
    )
  ).json();
  expect(
    revisions.some(
      (row: { source_type: string }) =>
        row.source_type === "participant_report",
    ),
  ).toBe(true);
  await page.reload();
  await expect(
    page.getByText("Attribution contestée", { exact: true }),
  ).toBeVisible();
  const state = await (await page.request.get(path)).json();
  const csrf = (await page.context().cookies()).find(
    (cookie) => cookie.name === "db_csrf",
  )!.value;
  const headers = { Origin: new URL(page.url()).origin, "X-CSRF-Token": csrf };
  expect(
    (
      await page.request.delete(`/api/v1/campaigns/${state.campaign_id}`, {
        headers,
      })
    ).status(),
  ).toBe(204);
  expect(
    (
      await page.request.delete("/api/v1/me", {
        headers,
        data: { confirmation: "SUPPRIMER", password },
      })
    ).status(),
  ).toBe(204);
});
