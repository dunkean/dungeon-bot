import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { mkdir } from "node:fs/promises";
const require = createRequire(new URL("../apps/web/package.json", import.meta.url));
const { chromium } = require("@playwright/test");
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto(process.env.DUNGEONBOT_HOST_URL || "http://127.0.0.1:8195");
  await page.getByRole("heading", { name: "DungeonBot Hôte", exact: true }).waitFor();
  await page.getByText("GPU CUDA", { exact: true }).waitFor();
  await page.waitForFunction(() => !document.querySelector("#pair").disabled);
  assert.equal(await page.getByRole("button", { name: "Déconnecter ce PC" }).isVisible(), false);
  await mkdir(new URL("../data/local-host", import.meta.url), { recursive: true });
  for (const [name, width, height] of [["desktop", 1280, 1000], ["mobile", 390, 844]]) {
    await page.setViewportSize({ width, height });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
    await page.screenshot({ path: new URL(`../data/local-host/ui-${name}.png`, import.meta.url).pathname, fullPage: true });
  }
  assert.deepEqual(errors, []);
  console.log("Local host UI: ready, no JavaScript errors, desktop/mobile without horizontal overflow.");
} finally { await browser.close(); }
