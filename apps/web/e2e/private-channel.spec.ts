import type { Page } from "@playwright/test";
import { expect, test } from "./fixtures";

test("a player pauses only their microphone and keeps agent questions and GM messages private", async ({
  page,
  browser,
}) => {
  const origin = new URL(test.info().project.use.baseURL!).origin;
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  async function post(target: Page, path: string, data?: unknown) {
    const csrf = (await target.context().cookies()).find(
      (cookie) => cookie.name === "db_csrf",
    )?.value;
    return target.request.post(path, {
      headers: { Origin: origin, ...(csrf ? { "X-CSRF-Token": csrf } : {}) },
      data,
    });
  }
  async function register(target: Page, name: string) {
    await target.goto("/");
    const response = await post(target, "/api/v1/auth/register", {
      email: `${name}-${Date.now()}@example.org`,
      password: "Private-browser-test-123",
      display_name: name,
    });
    expect(response.status()).toBe(201);
  }
  await register(page, "MD");
  const campaign = await post(page, "/api/v1/campaigns", {
    name: "Échanges privés · test navigateur",
  });
  const created = await post(
    page,
    `/api/v1/campaigns/${(await campaign.json()).id}/sessions`,
    { title: "Une question discrète" },
  );
  const id = (await created.json()).id;
  const base = `/api/v1/sessions/${id}`;
  const contexts = [];
  try {
    const players: Page[] = [];
    for (const name of ["Alice", "Bob"]) {
      const context = await browser.newContext({
        baseURL: origin,
        permissions: ["microphone"],
      });
      contexts.push(context);
      const player = await context.newPage();
      player.on("pageerror", (error) => errors.push(error.message));
      await player.goto("/");
      const invitation = await post(page, base + "/invite", {});
      const joined = await post(player, "/api/v1/invitations/redeem", {
        token: (await invitation.json()).token,
        display_name: name,
      });
      expect(joined.status()).toBe(200);
      await player.goto(`/sessions/${id}`);
      await player
        .getByRole("checkbox", { name: /J'accepte la capture/ })
        .check();
      await player
        .getByRole("button", {
          name: "Autoriser et tester mon microphone",
          exact: true,
        })
        .click();
      await expect(player.locator(".record-bar")).toContainText(
        "Microphone prêt",
      );
      players.push(player);
    }
    // The fixture runtime is explicit; it forwards synthetic PCM and invents no ASR.
    expect((await post(page, base + "/ready")).status()).toBe(200);
    expect((await post(page, base + "/start")).status()).toBe(200);
    const [alice, bob] = players;
    for (const player of players) {
      await expect(player.locator(".record-bar")).toContainText(
        "CAPTURE EN COURS",
      );
      await player
        .getByRole("button", { name: "En partie", exact: true })
        .click();
    }
    await alice
      .getByRole("button", {
        name: "Mettre mon enregistrement en pause",
        exact: true,
      })
      .click();
    await expect(
      alice.getByRole("button", {
        name: "Reprendre mon enregistrement",
        exact: true,
      }),
    ).toHaveAttribute("aria-pressed", "true");
    await expect
      .poll(async () => {
        const state = await (await alice.request.get(base)).json();
        return state.devices.find(
          (device: { owner_participant_id: string }) =>
            device.owner_participant_id === state.own_participant_id,
        )?.status;
      })
      .toBe("MUTED");
    expect((await (await page.request.get(base)).json()).status).toBe("LIVE");
    await expect(bob.locator(".session-presence")).toContainText(
      "CAPTURE EN COURS",
    );
    await alice
      .getByRole("button", {
        name: "Reprendre mon enregistrement",
        exact: true,
      })
      .click();
    await expect(alice.locator(".session-presence")).toContainText(
      "CAPTURE EN COURS",
    );
    await alice
      .getByRole("button", { name: "Question à l’agent", exact: true })
      .click();
    let dialog = alice.getByRole("dialog", {
      name: "Questions privées à l’agent",
    });
    await dialog
      .getByLabel("Question de règles ou de référence")
      .fill("Comment fonctionne la concentration ?");
    await dialog
      .getByRole("button", { name: "Demander en privé", exact: true })
      .click();
    await expect(dialog.locator(".private-answer").first()).toContainText(
      /concentration/i,
      { timeout: 30000 },
    );
    await dialog
      .getByRole("button", { name: "Fermer les échanges privés" })
      .click();
    await page.goto(`/sessions/${id}`);
    await expect(page.locator(".agent-notice")).toContainText("Alice");
    await expect(page.locator(".agent-notice")).toContainText(
      "Réponse disponible",
    );
    expect(
      (
        await (
          await bob.request.get(base + "/knowledge/private-questions")
        ).json()
      ).items,
    ).toEqual([]);
    await alice
      .getByRole("button", { name: "Message au MD", exact: true })
      .click();
    dialog = alice.getByRole("dialog", { name: "Messages privés avec le MD" });
    await expect(dialog.getByLabel("MD destinataire")).toHaveValue(/.+/);
    await dialog
      .getByLabel("Message confidentiel")
      .fill("Je cache la clé dans ma manche.");
    await dialog
      .getByRole("button", { name: "Envoyer en privé", exact: true })
      .click();
    await expect(
      dialog.getByText("Je cache la clé dans ma manche.", { exact: true }),
    ).toBeVisible();
    await expect(page.locator(".message-notice")).toContainText(
      "Je cache la clé dans ma manche.",
    );
    await page.locator(".message-notice").click();
    const gmDialog = page.getByRole("dialog", {
      name: "Messages privés avec le MD",
    });
    await gmDialog
      .getByLabel("Message confidentiel")
      .fill("Personne ne semble t’avoir vu.");
    await gmDialog
      .getByRole("button", { name: "Envoyer en privé", exact: true })
      .click();
    await expect(
      dialog.getByText("Personne ne semble t’avoir vu.", { exact: true }),
    ).toBeVisible();
    await gmDialog
      .getByRole("button", { name: "Fermer les échanges privés" })
      .click();
    expect(
      (await (await bob.request.get(base + "/private-messages")).json()).items,
    ).toEqual([]);
    for (const suffix of ["/events", "/snapshot", "/knowledge"]) {
      const text = await (await bob.request.get(base + suffix)).text();
      expect(text).not.toContain("Je cache la clé");
      expect(text).not.toContain("Comment fonctionne la concentration");
    }
    const output = process.env.DUNGEONBOT_PRIVATE_OUTPUT;
    if (output) {
      await page.locator(".private-channel").scrollIntoViewIfNeeded();
      await page.screenshot({ path: `${output}/md.png` });
      await alice.setViewportSize({ width: 390, height: 844 });
      await alice.screenshot({ path: `${output}/joueur-mobile.png` });
      expect(
        await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth + 1),
      ).toBe(true);
    }
    await alice.reload();
    await alice.getByRole("button", { name: /Message au MD/ }).click();
    await expect(
      alice.getByText("Je cache la clé dans ma manche.", { exact: true }),
    ).toBeVisible();
    await post(page, base + "/pause");
    expect(errors).toEqual([]);
  } finally {
    for (const context of contexts) await context.close();
  }
});
