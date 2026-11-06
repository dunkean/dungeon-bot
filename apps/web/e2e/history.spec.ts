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
    const searching = request.searchParams.get("q") === "serrure";
    if (searching) {
      utterances.splice(0, utterances.length, {
        ...utterances[0],
        utterance_id: uuid(42),
        start_ms: 42,
        end_ms: 43,
        text: "[TEST UI] La vieille serrure",
        raw_text: "[TEST UI] La vieille serrure",
      });
    }
    const session = await page.request.get(`/api/v1/sessions/${id}`);
    const state = await session.json();
    await route.fulfill({
      json: {
        session_id: id,
        session_seq: state.last_seq,
        total_visible: searching ? 1 : 20000,
        utterances,
        older_cursor:
          begin && !searching
            ? { start_ms: begin, utterance_id: uuid(begin) }
            : null,
      },
    });
  });
  await page.reload();
  await expect(
    page.getByText(
      "500 réplique(s) chargée(s). Recherche et filtres sur toute la transcription.",
      { exact: true },
    ),
  ).toBeVisible();
  expect(await page.locator(".utterance").count()).toBeLessThan(30);
  await page
    .getByRole("button", { name: "Charger les répliques antérieures" })
    .click();
  await expect(
    page.getByText(
      "1000 réplique(s) chargée(s). Recherche et filtres sur toute la transcription.",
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
  await page.getByLabel("Rechercher", { exact: true }).fill("serrure");
  await expect(
    page.getByText("[TEST UI] La vieille serrure", { exact: true }),
  ).toBeVisible();
  await expect(page.locator(".utterance")).toHaveCount(1);
  await expect(
    page.getByRole("button", { name: "Charger les répliques antérieures" }),
  ).toHaveCount(0);
  const clip = "10000000-0000-4000-8000-000000000042";
  let audioAvailable = true;
  // Explicit non-speech UI audio fixture. Storage/ACLs have separate API tests.
  await page.route(`**/api/v1/sessions/${id}/retained-audio?**`, (route) =>
    route.fulfill({
      json: audioAvailable
        ? [
            {
              id: clip,
              start_ms: 42000,
              end_ms: 42200,
              expires_at: new Date(Date.now() + 3600000).toISOString(),
            },
          ]
        : [],
    }),
  );
  const pcm = Int16Array.from({ length: 3200 }, (_, i) =>
    Math.round(Math.sin((2 * Math.PI * 220 * i) / 16000) * 6000),
  );
  await page.route(`**/api/v1/sessions/${id}/retained-audio/${clip}`, (route) =>
    route.fulfill({
      body: Buffer.from(pcm.buffer),
      contentType: "application/octet-stream",
      headers: { "X-Audio-Format": "pcm16le;rate=16000;channels=1" },
    }),
  );
  await page.getByLabel("Conserver l’audio de partie", { exact: true }).check();
  await page
    .getByLabel("Conservation audio (jours)", { exact: true })
    .fill("2");
  await page
    .getByLabel("Conservation de la transcription (jours)", { exact: true })
    .fill("14");
  await page
    .getByRole("button", { name: "Enregistrer les paramètres", exact: true })
    .click();
  await expect(
    page.getByText("Transcription : 14 jour(s) après la fin de partie.", {
      exact: true,
    }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Choisir l’extrait à 42.0 s", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Charger cet extrait", exact: true })
    .click();
  const player = page.locator('audio[aria-label="Charger cet extrait"]');
  await expect(player).toHaveAttribute("src", /^blob:/);
  await expect
    .poll(() =>
      player.evaluate((element: HTMLAudioElement) => element.readyState),
    )
    .toBeGreaterThanOrEqual(1);
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(360);
  await page.screenshot({
    path: test.info().outputPath("history-mobile.png"),
    fullPage: true,
  });
  audioAvailable = false;
  await page
    .getByRole("button", {
      name: "Purger l’audio conservé et désactiver sa conservation",
      exact: true,
    })
    .click();
  await expect(player).toHaveCount(0);
  await page
    .getByLabel("Confirmer la suppression de la partie", { exact: true })
    .fill("SUPPRIMER");
  await page
    .getByRole("button", {
      name: "Supprimer définitivement cette partie",
      exact: true,
    })
    .click();
  await expect(
    page.getByRole("heading", { name: "Test de lecture", level: 1 }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Déconnexion", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "Se connecter", exact: true }),
  ).toBeVisible();
  await expect(page.locator(".utterance")).toHaveCount(0);
});
