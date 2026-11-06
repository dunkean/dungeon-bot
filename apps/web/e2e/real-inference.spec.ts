import { test, expect } from "@playwright/test";

test("browser PCM traverses real models and persists audited hypotheses", async ({
  page,
}) => {
  test.skip(
    process.env.DUNGEONBOT_REAL_ML !== "1",
    "Requires explicit real GPU services and a consented or synthetic speech WAV",
  );
  expect(process.env.DUNGEONBOT_TEST_WAV).toBeTruthy();
  expect(["synthetic", "consented_recording"]).toContain(
    process.env.DUNGEONBOT_TEST_AUDIO_SOURCE,
  );
  await page.goto("/");
  await page
    .getByRole("button", { name: "Créer un compte", exact: true })
    .click();
  await page.getByLabel("Votre pseudo").fill("MJ GPU synthétique");
  await page
    .getByLabel("E-mail", { exact: true })
    .fill(`gpu-${Date.now()}@example.org`);
  await page
    .getByLabel("Mot de passe", { exact: true })
    .fill("Passphrase-synthetic-test-123");
  await page
    .getByRole("button", { name: "Créer mon compte", exact: true })
    .click();
  await expect(
    page.getByLabel("Nom de la campagne", { exact: true }),
  ).toBeVisible();
  const health = await (await page.request.get("/api/v1/health/gpu")).json();
  expect(health.ready).toBe(true);
  expect(health.models.asr).toContain("Voxtral");
  expect(health.models.diarization).toContain("Nemotron");
  expect(health.models.embedding).toContain("Wespeaker");
  expect(JSON.stringify(health.models)).not.toMatch(/mock|DEMO/);
  await page
    .getByLabel("Nom de la campagne", { exact: true })
    .fill("Vraie inférence, voix TTS");
  await page
    .getByRole("button", { name: "Créer la campagne", exact: true })
    .click();
  await page.getByLabel("Titre", { exact: true }).fill("Test GPU audité");
  await page
    .getByRole("button", { name: "Créer le lobby", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Test GPU audité", exact: true }),
  ).toBeVisible();
  const apiPath = new URL(page.url()).pathname.replace(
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
  await expect(page.getByRole("status")).toContainText("CAPTURE EN COURS", {
    timeout: 20000,
  });
  await expect
    .poll(
      async () => {
        const ledger = await (
          await page.request.get(`${apiPath}/events`)
        ).json();
        return ledger.some(
          (event: { event_type: string }) =>
            event.event_type === "utterance.classification",
        );
      },
      { timeout: 30000 },
    )
    .toBe(true);
  page.once("dialog", (dialog) => void dialog.accept());
  await page.getByRole("button", { name: "Arrêter", exact: true }).click();
  await expect(page.locator(".title-row>.badge")).toHaveText("Arrêtée");
  const snapshot = await (await page.request.get(`${apiPath}/snapshot`)).json();
  const final = snapshot.utterances.find(
    (row: { raw_text: string; status: string }) =>
      row.raw_text && row.status === "INTERPRETED",
  );
  expect(final).toBeTruthy();
  expect(final.model_id).toBe(health.classification.configured_model);
  expect(final.sources.length).toBeGreaterThan(0);
  expect(final.person_id).toBeNull(); // No enrolled candidate: ownership cannot invent identity.
  expect(final.raw_text).not.toContain("[DÉMO]");
  const revisions = await (
    await page.request.get(
      `${apiPath}/utterances/${final.utterance_id}/revisions`,
    )
  ).json();
  expect(
    revisions.filter(
      (row: { source_type: string }) =>
        row.source_type === "utterance.partial" ||
        row.source_type === "utterance.final",
    ).length,
  ).toBeGreaterThan(1);
  expect(
    revisions.some(
      (row: { source_type: string; model_id: string }) =>
        row.source_type === "utterance.final" &&
        row.model_id.includes("Voxtral"),
    ),
  ).toBe(true);
  const rawBefore = final.raw_text;
  await page.reload();
  const after = await (await page.request.get(`${apiPath}/snapshot`)).json();
  expect(
    after.utterances.find(
      (row: { utterance_id: string }) =>
        row.utterance_id === final.utterance_id,
    ).raw_text,
  ).toBe(rawBefore);
  const exported = await (
    await page.request.get(`${apiPath}/export?format=json`)
  ).json();
  expect(JSON.stringify(exported)).toContain(rawBefore);
});
