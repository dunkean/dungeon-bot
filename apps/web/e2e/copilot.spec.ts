import { expect, test } from "@playwright/test";
import { installCopilotDemo } from "./fixtures/copilot";

test("GM verifies sharing, lexicon, clue and recap without automatic canon", async ({
  page,
}) => {
  const demo = await installCopilotDemo(page);
  await page.goto(`/sessions/${demo.sessionId}`);
  await page.getByRole("button", { name: "Assistant", exact: true }).click();
  if (process.env.DUNGEONBOT_CAPTURE_DIR)
    await page.screenshot({
      path: process.env.DUNGEONBOT_CAPTURE_DIR + "/05-assistant-md.png",
      fullPage: true,
    });
  await page
    .getByLabel("À découvrir · Indice : le sceau de la clé", { exact: true })
    .click();
  await expect(
    page.getByLabel("Découvert · Indice : le sceau de la clé", { exact: true }),
  ).toBeChecked();
  await page
    .getByRole("button", { name: "Nouvelle note", exact: true })
    .click();
  const dialog = page.getByRole("dialog");
  await dialog
    .getByLabel("Titre de la note", { exact: true })
    .fill("SECRET-NERA-KEY");
  await dialog
    .getByLabel("Contenu vérifié", { exact: true })
    .fill("Le sceau appartient à la famille de Kael.");
  await dialog
    .getByText("Vérifier la vue d’un joueur avant publication", { exact: true })
    .click();
  await dialog
    .getByLabel("Joueur à prévisualiser", { exact: true })
    .selectOption(demo.aliceId);
  await dialog
    .getByRole("button", { name: "Afficher l’aperçu joueur", exact: true })
    .click();
  await expect(
    dialog.getByText("Ce joueur ne verra pas cette note.", { exact: true }),
  ).toBeVisible();
  expect(demo.notes).toHaveLength(0);
  await dialog
    .getByLabel("Qui peut lire cette note ?", { exact: true })
    .selectOption("selected");
  await dialog.getByLabel("Alice", { exact: true }).check();
  await dialog
    .getByRole("button", { name: "Afficher l’aperçu joueur", exact: true })
    .click();
  await expect(
    dialog.getByRole("heading", { name: "SECRET-NERA-KEY", exact: true }),
  ).toBeVisible();
  await dialog
    .getByRole("button", { name: "Enregistrer la note", exact: true })
    .click();
  await expect(dialog).toBeHidden();
  expect(demo.notes).toHaveLength(1);
  await page.getByRole("button", { name: "Lexique", exact: true }).click();
  await page
    .getByRole("button", { name: "Nouvelle note", exact: true })
    .click();
  await dialog.getByLabel("Titre de la note", { exact: true }).fill("Néra");
  await dialog
    .getByLabel("Contenu vérifié", { exact: true })
    .fill("La gardienne de la clé.");
  await dialog
    .getByLabel("Formes à corriger (séparées par une virgule)", { exact: true })
    .fill("Nera, Neira");
  await dialog
    .getByLabel("Statut de l’information", { exact: true })
    .selectOption("confirmed");
  await dialog
    .getByLabel("Qui peut lire cette note ?", { exact: true })
    .selectOption("table");
  await dialog
    .getByRole("button", { name: "Enregistrer la note", exact: true })
    .click();
  await expect(dialog).toBeHidden();
  expect(demo.notes.find((n) => n.kind === "lexicon")?.aliases).toEqual([
    "Nera",
    "Neira",
  ]);
  await page
    .getByRole("button", { name: "Bilan de séance", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Préparer le bilan", exact: true })
    .click();
  await expect(
    page.getByText("Extraits à valider, sans génération IA.", { exact: true }),
  ).toBeVisible();
  expect(demo.notes).toHaveLength(2);
  if (process.env.DUNGEONBOT_CAPTURE_DIR)
    await page.screenshot({
      path: process.env.DUNGEONBOT_CAPTURE_DIR + "/06-bilan-md.png",
      fullPage: true,
    });
  await page.getByLabel("Conserver cette promesse", { exact: true }).check();
  await page
    .getByLabel("Texte à confirmer", { exact: true })
    .fill("Le groupe promet à Néra de retrouver son frère.");
  await page
    .getByRole("button", { name: "Valider le bilan · 1 note(s)", exact: true })
    .click();
  await expect(page.getByText(/Bilan validé par le MD/)).toBeVisible();
  expect(demo.notes).toHaveLength(3);
  expect(demo.notes.at(-1)?.visibility).toBe("gm");
  demo.setViewer(demo.aliceId);
  await page.reload();
  await page.getByRole("button", { name: "Mémoire", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "SECRET-NERA-KEY", exact: true }),
  ).toBeVisible();
  demo.setViewer(demo.bobId);
  await page.reload();
  await page.getByRole("button", { name: "Mémoire", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "SECRET-NERA-KEY", exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByRole("heading", { name: "Néra", exact: true }),
  ).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  expect(
    demo.requests.some(
      (p) =>
        p.includes("/devices") ||
        p.endsWith("/assistant") ||
        p.includes("/local-host"),
    ),
  ).toBe(false);
});

test("quick help separates improvisation, handles errors and player presentation", async ({
  page,
}) => {
  const demo = await installCopilotDemo(page);
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.goto(`/sessions/${demo.sessionId}`);
  await page
    .getByRole("button", { name: "Aide-moi maintenant", exact: true })
    .click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "Improviser", exact: true }).click();
  demo.failNextHelp();
  await dialog
    .getByRole("button", { name: "Consulter mon assistant", exact: true })
    .click();
  await expect(dialog.getByRole("alert")).toHaveText(
    "Sources momentanément indisponibles",
  );
  await dialog
    .getByRole("button", { name: "Consulter mon assistant", exact: true })
    .click();
  await expect(
    dialog.getByRole("heading", { name: "Éléments retrouvés", exact: true }),
  ).toBeVisible();
  await expect(
    dialog.getByRole("heading", {
      name: "Pistes d’improvisation · à votre choix",
      exact: true,
    }),
  ).toBeVisible();
  if (process.env.DUNGEONBOT_CAPTURE_DIR)
    await page.screenshot({
      path: process.env.DUNGEONBOT_CAPTURE_DIR + "/07-aide-rapide.png",
    });
  await expect(
    dialog.getByRole("button", {
      name: "Demander une variation à l’IA locale",
      exact: true,
    }),
  ).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  demo.setViewer(demo.aliceId);
  await page.reload();
  await expect(
    page.getByRole("button", { name: "Aide-moi maintenant", exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "Scénario MD", exact: true }),
  ).toHaveCount(0);
  await page.getByRole("button", { name: "Mémoire", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Mémoire de campagne", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Nouvelle note", exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByText("Le MD n’a partagé aucune note correspondante avec vous.", {
      exact: true,
    }),
  ).toBeVisible();
  expect(errors).toEqual([]);
});
