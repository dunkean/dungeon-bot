import { test, expect } from "@playwright/test";

test("long history renders a bounded DOM and supports accessible paging", async ({
  page,
}) => {
  await page.setViewportSize({ width: 360, height: 780 });
  await page.goto("/");
  await page
    .getByRole("button", { name: "Créer un compte", exact: true })
    .click();
  await page.getByLabel("Votre pseudo").fill("Lecteur");
  await page
    .getByLabel("E-mail", { exact: true })
    .fill(`history-${Date.now()}@example.org`);
  await page
    .getByLabel("Mot de passe", { exact: true })
    .fill("Une-passphrase-de-test-123");
  await page
    .getByRole("button", { name: "Créer mon compte", exact: true })
    .click();
  await page
    .getByLabel("Nom de la campagne", { exact: true })
    .fill("Test de lecture");
  await page
    .getByRole("button", { name: "Créer la campagne", exact: true })
    .click();
  await page.getByLabel("Titre", { exact: true }).fill("Chronique longue");
  await page
    .getByRole("button", { name: "Créer le lobby", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Chronique longue", level: 1 }),
  ).toBeVisible();
  const id = new URL(page.url()).pathname.split("/")[2];
  const uuid = (i: number) =>
    `00000000-0000-4000-8000-${String(i).padStart(12, "0")}`;
  // A named UI fixture only. Auth/session ACLs use the real API; inference is not claimed.
  await page.route(`**/api/v1/sessions/${id}/snapshot**`, async (route) => {
    const request = new URL(route.request().url());
    const end = request.searchParams.has("before_ms")
      ? Number(request.searchParams.get("before_ms"))
      : 20000;
    const begin = Math.max(0, end - 500);
    const utterances = Array.from({ length: end - begin }, (_, index) => {
      const i = begin + index;
      return {
        utterance_id: uuid(i),
        session_id: id,
        start_ms: i,
        end_ms: i + 1,
        person_id: null,
        character_id: null,
        status: "FINAL_ASR",
        revision: 1,
        text: `[TEST UI] Réplique ${i}`,
        raw_text: `[TEST UI] Réplique ${i}`,
        category: "UNKNOWN",
        overlap: false,
        speaker_confidence: 0,
        needs_review: true,
        model_id: "TEST-DOM-NOT-INFERENCE",
        timing_precision: "segment",
        primary_stream_id: null,
        superseded_by: null,
        sources: [],
      };
    });
    const session = await page.request.get(`/api/v1/sessions/${id}`);
    const state = await session.json();
    await route.fulfill({
      json: {
        session_id: id,
        session_seq: state.last_seq,
        total_visible: 20000,
        utterances,
        older_cursor: begin
          ? { start_ms: begin, utterance_id: uuid(begin) }
          : null,
      },
    });
  });
  await page.reload();
  await expect(
    page.getByText(
      "500 réplique(s) chargée(s). Les filtres portent sur cette sélection.",
      { exact: true },
    ),
  ).toBeVisible();
  expect(await page.locator(".utterance").count()).toBeLessThan(30);
  await page
    .getByRole("button", { name: "Charger les répliques antérieures" })
    .click();
  await expect(
    page.getByText(
      "1000 réplique(s) chargée(s). Les filtres portent sur cette sélection.",
      { exact: true },
    ),
  ).toBeVisible();
  expect(await page.locator(".utterance").count()).toBeLessThan(30);
  await page
    .getByRole("button", { name: "Lecture par pages (accessible)" })
    .click();
  await expect(page.getByText("Page 1 sur 20", { exact: true })).toBeVisible();
  expect(await page.locator(".utterance").count()).toBe(50);
  await page
    .getByRole("button", { name: "Page suivante", exact: true })
    .click();
  await expect(page.getByText("Page 2 sur 20", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Déconnexion", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "Se connecter", exact: true }),
  ).toBeVisible();
  await expect(page.locator(".utterance")).toHaveCount(0);
});
