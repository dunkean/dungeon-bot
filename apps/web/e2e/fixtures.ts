import { test as base, expect, type Page } from "@playwright/test";

export { expect };

/**
 * Each scenario comes from its own network address. The API allows five registrations per address
 * every five minutes; the whole suite creates more accounts than that, and the limit must stay as is.
 */
export const test = base.extend({
  extraHTTPHeaders: async ({}, use, testInfo) => {
    let hash = 0;
    for (const char of `${testInfo.testId}:${testInfo.retry}:${Date.now()}`)
      hash = (hash * 31 + char.charCodeAt(0)) >>> 0;
    await use({
      "X-Forwarded-For": `10.${(hash >>> 16) & 255}.${(hash >>> 8) & 255}.${hash & 255}`,
    });
  },
});

/** The dashboard once signed in. */
export const expectDashboard = (page: Page) =>
  expect(
    page.getByRole("button", { name: "Nouvelle campagne", exact: true }),
  ).toBeVisible();

export async function createCampaign(page: Page, name: string) {
  await page
    .getByRole("button", { name: "Nouvelle campagne", exact: true })
    .click();
  await page.getByLabel("Nom de la campagne", { exact: true }).fill(name);
  await page
    .getByRole("button", { name: "Créer la campagne", exact: true })
    .click();
}

/** The session page keeps the transcript and the settings on separate tabs. */
export const openTab = (page: Page, name: "En partie" | "La table") =>
  page
    .getByRole("navigation", { name: "Espaces de la partie" })
    .getByRole("button", { name, exact: true })
    .click();
