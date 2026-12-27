import { createCampaign, expect, openTab, test } from "./fixtures";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

test("D&D 5e: selected SRD, live diarized transcript and parallel sourced knowledge", async ({
  page,
  browser,
}) => {
  test.setTimeout(180000);
  const hostURL = process.env.DUNGEONBOT_HOST_TEST_URL;
  const output = process.env.DUNGEONBOT_DD5_OUTPUT;
  test.skip(
    !hostURL || !output,
    "Run scripts/run_dd5_demo.py --verify with isolated services",
  );
  const real = process.env.DUNGEONBOT_DD5_REAL === "1";
  const host = await browser.newPage();
  await host.goto(hostURL!);
  await expect(
    host.getByRole("button", { name: "Valider et connecter ce PC" }),
  ).toBeEnabled({ timeout: 90000 });
  const health = (await (await host.request.get(hostURL! + "/status")).json())
    .health;
  if (real) {
    expect(health.mode).toBe("production");
    expect(health.checks.gpu).toBe(true);
    expect(health.checks.llm).toBe(true);
  } else {
    expect(health.mode).toBe("demo");
    await expect(
      host.getByText("DÉMONSTRATION", { exact: false }),
    ).toBeVisible();
  }
  await page.goto("/");
  await page
    .getByRole("button", { name: "Créer un compte", exact: true })
    .click();
  await page.getByLabel("Votre pseudo").fill("MJ démonstrateur DD5");
  await page
    .getByLabel("E-mail", { exact: true })
    .fill(`dd5-${Date.now()}@example.org`);
  await page
    .getByLabel("Mot de passe", { exact: true })
    .fill("Demonstration-local-only-passphrase-123");
  await page
    .getByRole("button", { name: "Créer mon compte", exact: true })
    .click();
  await createCampaign(page, "D&D 5e · Les portes du vieux donjon");
  await expect(page.getByLabel("Base de jeu", { exact: true })).toContainText(
    "D&D révisé 2024 — SRD 5.2.1",
  );
  await page
    .getByLabel("Titre", { exact: true })
    .fill(
      real
        ? "DD5 · Deux voix synthétiques, modèles réels"
        : "DD5 · ASR de démonstration, vraie base SRD",
    );
  await page
    .getByRole("button", { name: "Créer le lobby", exact: true })
    .click();
  await page.waitForURL(/\/sessions\//);
  const id = new URL(page.url()).pathname.split("/")[2];
  const api = `/api/v1/sessions/${id}`;
  expect((await (await page.request.get(api)).json()).knowledge_base_id).toBe(
    "dnd5e-srd-2024",
  );
  await page
    .getByRole("button", { name: "Créer un lien d’appairage", exact: true })
    .click();
  const pairing = await page
    .getByLabel("Lien temporaire", { exact: false })
    .inputValue();
  await host.getByLabel("Lien d’appairage du lobby").fill(pairing);
  await host
    .getByRole("button", { name: "Valider et connecter ce PC" })
    .click();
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
  // Answering the rules questions heard at the table is the organiser's choice, off by default.
  await openTab(page, "En partie");
  const [enabled] = await Promise.all([
    page.waitForResponse((reply) => reply.url().endsWith("/knowledge/auto")),
    page.getByRole("checkbox", { name: /^Réponses automatiques/ }).check(),
  ]);
  expect(enabled.ok()).toBe(true);
  await openTab(page, "La table");
  await page
    .getByRole("button", { name: "Préparer le démarrage", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Démarrer la partie", exact: true })
    .click();
  await expect(page.locator(".record-bar")).toContainText("CAPTURE EN COURS", {
    timeout: 20000,
  });
  if (!real) {
    await openTab(page, "En partie");
    await expect(page.locator(".utterance.partial").first()).toBeVisible({
      timeout: 15000,
    });
    await page
      .getByRole("button", {
        name: "Mettre mon enregistrement en pause",
        exact: true,
      })
      .click();
  }
  await openTab(page, "En partie");
  await expect
    .poll(
      async () => {
        const data = await (await page.request.get(api + "/knowledge")).json();
        return data.items.some(
          (job: {
            utterance_id: string | null;
            status: string;
            result: { citations: unknown[] } | null;
          }) =>
            job.utterance_id &&
            job.status === "answered" &&
            job.result?.citations.length,
        );
      },
      { timeout: 90000, intervals: [1000] },
    )
    .toBeTruthy();
  if (real) {
    await expect
      .poll(
        async () => {
          const data = await (await page.request.get(api + "/snapshot")).json();
          return data.utterances.filter(
            (utterance: { status: string }) => utterance.status !== "PARTIAL",
          ).length;
        },
        { timeout: 90000, intervals: [1000] },
      )
      .toBeGreaterThanOrEqual(2);
  }
  await expect(
    page
      .locator(".knowledge-card")
      .filter({ hasText: /[Cc]oncentration/ })
      .first(),
  ).toBeVisible({ timeout: 10000 });
  const panel = page.getByRole("complementary", {
    name: "Références de la partie",
  });
  await panel.getByText("Poser une question aux références").click();
  await panel
    .getByLabel("Question à la base")
    .fill("Combien de dégâts inflige boule de feu ?");
  await panel.getByRole("button", { name: "Consulter les références" }).click();
  await expect(
    panel.locator(".knowledge-card").filter({ hasText: /8d6/ }).first(),
  ).toBeVisible({ timeout: 45000 });
  await panel.getByLabel("Question à la base").fill("Qui est Elminster ?");
  await panel.getByRole("button", { name: "Consulter les références" }).click();
  await expect(
    panel.getByText("Cette information n’a pas été trouvée", { exact: false }),
  ).toBeVisible({ timeout: 15000 });
  const snapshot = await (await page.request.get(api + "/snapshot")).json();
  const jobs = (await (await page.request.get(api + "/knowledge")).json())
    .items;
  const labels = [
    ...new Set(
      snapshot.utterances.flatMap(
        (utterance: { sources: { local_speaker_id: string | null }[] }) =>
          utterance.sources
            .map((source) => source.local_speaker_id)
            .filter(Boolean),
      ),
    ),
  ];
  if (real) {
    expect(labels.length).toBeGreaterThanOrEqual(2);
    expect(
      jobs.some(
        (job: { result: { method: string } | null }) =>
          job.result?.method === "local_llm",
      ),
    ).toBe(true);
    expect(
      snapshot.utterances.some(
        (utterance: { model_id: string }) =>
          !utterance.model_id.includes("DEMO"),
      ),
    ).toBe(true);
  }
  await mkdir(output!, { recursive: true });
  for (const [name, width, height] of [
    ["desktop", 1440, 1100],
    ["mobile", 390, 844],
  ] as const) {
    await page.setViewportSize({ width, height });
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth > innerWidth,
      ),
    ).toBe(false);
    await page.screenshot({
      path: path.join(output!, `dd5-${name}.png`),
      fullPage: true,
    });
  }
  await writeFile(
    path.join(output!, "report.json"),
    JSON.stringify(
      {
        mode: real
          ? "real_models_synthetic_speech"
          : "demo_asr_real_srd_retrieval",
        session_url: page.url(),
        base_id: "dnd5e-srd-2024",
        models: health.models,
        cuda: health.hardware?.cuda_available,
        transcript_utterances: snapshot.utterances.length,
        local_speaker_labels: labels,
        knowledge_answers: jobs.filter(
          (job: { status: string }) => job.status === "answered",
        ).length,
        local_llm_answers: jobs.filter(
          (job: { result: { method: string } | null }) =>
            job.result?.method === "local_llm",
        ).length,
        missing_lore_refused: jobs.some(
          (job: { status: string }) => job.status === "no_match",
        ),
      },
      null,
      2,
    ),
  );
  page.once("dialog", (dialog) => void dialog.accept());
  await page.getByRole("button", { name: "Arrêter", exact: true }).click();
  await expect(page.locator(".hero-kicker")).toHaveText("Arrêtée", {
    timeout: 45000,
  });
  await host.close();
});
