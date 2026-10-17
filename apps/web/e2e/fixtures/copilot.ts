import type { Page } from "@playwright/test";

/** Explicit UI fixture. No audio, real account, or compute provider is contacted. */
export async function installCopilotDemo(page: Page) {
  const sessionId = "11111111-1111-4111-8111-111111111111";
  const campaignId = "22222222-2222-4222-8222-222222222222";
  const gmId = "33333333-3333-4333-8333-333333333333";
  const aliceId = "44444444-4444-4444-8444-444444444444";
  const bobId = "55555555-5555-4555-8555-555555555555";
  const docId = "66666666-6666-4666-8666-666666666666";
  const utteranceId = "77777777-7777-4777-8777-777777777777";
  let viewer = gmId;
  let failure = false;
  const requests: string[] = [];
  const source = { kind: "utterance", id: utteranceId, revision: "1" };
  const sceneSource = {
    document_id: docId,
    document_title: "Le phare des brumes.md",
    revision: "a".repeat(64),
    line_start: 1,
    line_end: 12,
  };
  const scene = {
    id: docId + ":scene:1",
    title: "La crique de Valombre",
    details:
      "Néra attend sous le vieux ponton. Elle conserve la clé de cuivre.\n### PNJ : Néra\nElle cherche son frère.\n### Indice : le sceau de la clé\nLe sceau est gravé sous la clé.",
    source: sceneSource,
  };
  const clue = {
    id: "clue-1",
    title: "Indice : le sceau de la clé",
    details: "Le sceau est gravé sous la clé.",
    source: { ...sceneSource, line_start: 5, line_end: 6 },
    discovered: false,
  };
  const proposal = {
    id: "promise-1",
    kind: "promise",
    title: "Retrouver le frère de Néra",
    body: "Nous promettons de retrouver son frère.",
    status: "rumor",
    visibility: "gm",
    sources: [source],
    reason: "Propos relevés dans la transcription, à vérifier.",
  };
  const state = {
    version: 1,
    quiet: false,
    scene,
    scene_origin: "confirmed",
    brief: {
      people: [
        {
          ...scene,
          id: "npc-1",
          title: "PNJ : Néra",
          details: "Elle cherche son frère.",
        },
      ],
      clues: [clue],
      questions: [],
    },
    upcoming: [
      {
        ...scene,
        id: "event-1",
        kind: "event",
        title: "Les trois coups de cloche",
        details:
          "Trois coups résonnent depuis le phare. Néra reconnaît le signal.",
      },
    ],
    suggestions: [
      {
        ...proposal,
        kind: "memory",
        memory_kind: "promise",
        decision: "pending",
      },
    ],
    recap: null as Record<string, unknown> | null,
    recap_version: 0,
    transcript_count: 2,
  };
  type Note = {
    id: string;
    version: number;
    title: string;
    body: string;
    kind: string;
    status: string;
    visibility: string;
    recipient_ids: string[];
    aliases: string[];
    sources: (typeof source)[];
  };
  const notes: Note[] = [];
  const people = [
    { id: gmId, display_name: "Camille", is_ephemeral: false },
    { id: aliceId, display_name: "Alice", is_ephemeral: false },
    { id: bobId, display_name: "Bob", is_ephemeral: false },
  ];
  const manifests = [
    ["gm-assistant", "Assistant du MD"],
    ["scenario", "Suivi de scénario"],
    ["private-messages", "Messages privés"],
    ["knowledge", "Références documentaires"],
    ["system.dnd5e", "D&D 5e"],
    ["initiative", "Initiative"],
    ["character-sheets", "Fiches de personnage"],
    ["import.fightclub", "Import Fight Club"],
  ].map(([id, name]) => ({
    id,
    name,
    description: name,
    version: "1.0.0",
    enabled: true,
    requires: [],
    capabilities: [],
  }));
  const session = () => ({
    id: sessionId,
    campaign_id: campaignId,
    title: "Le phare des brumes",
    status: "LIVE",
    version: 1,
    last_seq: 1,
    knowledge_base_id: null,
    knowledge_revision: null,
    can_manage: viewer === gmId,
    can_supply_compute: false,
    own_participant_id: viewer,
    settings: {
      retain_audio: false,
      remote_llm_opt_in: false,
      audio_retention_days: 7,
      transcript_retention_days: null,
    },
    participants: people.map((p, i) => ({
      participant_id: p.id,
      person: p,
      role: i ? "player" : "owner",
      roles: [i ? "player" : "gm"],
      is_player: i > 0,
      is_compute_provider: false,
      gm_from_campaign: i === 0,
      character_id: null,
      character_name: null,
      voice_enrolled: true,
      capture_consent: true,
    })),
    characters: [],
    devices: [],
    started_at: null,
  });
  await page.routeWebSocket("**/ws/v1/**", (ws) =>
    ws.send(JSON.stringify({ type: "heartbeat" })),
  );
  await page.route("**/api/v1/**", async (route) => {
    const req = route.request(),
      url = new URL(req.url()),
      path = url.pathname,
      method = req.method();
    requests.push(method + " " + path);
    const body = method !== "GET" && req.postData() ? req.postDataJSON() : {};
    let data: unknown;
    if (path === "/api/v1/me")
      data = {
        user_id: viewer,
        email: "demo@example.test",
        is_admin: false,
        person: people.find((p) => p.id === viewer),
      };
    else if (path.endsWith("/copilot/memories")) {
      if (method === "POST") {
        const note = { ...body, id: crypto.randomUUID(), version: 1 };
        notes.unshift(note);
        data = note;
      } else
        data = {
          items: notes
            .filter(
              (n) =>
                viewer === gmId ||
                (n.status !== "rejected" &&
                  (n.visibility === "table" ||
                    (n.visibility === "selected" &&
                      n.recipient_ids.includes(viewer)))),
            )
            .map((n) => (viewer === gmId ? n : { ...n, sources: [] })),
          limit: 200,
        };
    } else if (path.includes("/copilot/memories/")) {
      const index = notes.findIndex((n) => n.id === path.split("/").at(-1));
      if (index < 0)
        return route.fulfill({
          status: 404,
          json: { detail: "Note introuvable" },
        });
      if (method === "DELETE") {
        notes.splice(index, 1);
        return route.fulfill({ status: 204 });
      }
      notes[index] = {
        ...notes[index],
        ...body,
        version: notes[index].version + 1,
      };
      data = notes[index];
    } else if (path.endsWith("/copilot/preview")) {
      const note = body.memory,
        visible =
          note.status !== "rejected" &&
          (note.visibility === "table" ||
            (note.visibility === "selected" &&
              note.recipient_ids.includes(body.person_id)));
      data = {
        visible,
        item: visible
          ? { title: note.title, body: note.body, status: note.status }
          : null,
      };
    } else if (path.endsWith("/copilot/help")) {
      if (failure) {
        failure = false;
        return route.fulfill({
          status: 503,
          json: { detail: "Sources momentanément indisponibles" },
        });
      }
      data = {
        method: "extractive_and_templates",
        note: "Les idées restent au choix du MD.",
        not_found: false,
        facts: [
          {
            title: "Néra et la clé",
            text: "Néra attend avec la clé de cuivre.",
            status: "document",
            sources: [
              {
                kind: "document",
                id: docId,
                revision: sceneSource.revision,
                label: sceneSource.document_title,
                line_start: 1,
                line_end: 2,
              },
            ],
          },
        ],
        ideas:
          body.intent === "improvise"
            ? [
                {
                  title: "Une faveur en échange",
                  text: "Un interlocuteur demande une faveur pour aider.",
                },
              ]
            : [],
        current_scene: scene,
        upcoming: state.upcoming,
      };
    } else if (path.endsWith("/copilot/preferences")) {
      if (body.quiet !== undefined) state.quiet = body.quiet;
      if (body.discovered) clue.discovered = body.discovered.includes(clue.id);
      state.version++;
      data = { version: state.version };
    } else if (path.includes("/copilot/suggestions/")) {
      if (body.action === "dismiss" || body.action === "later")
        state.suggestions = [];
      else state.suggestions[0].decision = "accept";
      state.version++;
      data = { version: state.version };
    } else if (path.endsWith("/copilot/recap/approve")) {
      for (const note of body.notes)
        notes.push({
          ...note,
          id: crypto.randomUUID(),
          version: 1,
          kind: "promise",
          status: "confirmed",
          visibility: "gm",
          recipient_ids: [],
          sources: [source],
          aliases: [],
        });
      state.recap = { ...state.recap, status: "approved" };
      state.recap_version++;
      state.version++;
      data = { recap_version: state.recap_version };
    } else if (path.endsWith("/copilot/recap")) {
      state.recap = {
        status: "draft",
        note: "Extraits à valider, sans génération IA.",
        summary: [{ id: "summary", text: proposal.body, sources: [source] }],
        proposals: [proposal],
        next: state.upcoming,
        coverage: { included: 2, total: 2, partial: false },
      };
      state.recap_version++;
      state.version++;
      data = { recap: state.recap, recap_version: state.recap_version };
    } else if (path.endsWith("/copilot"))
      data = { ...state, suggestions: state.quiet ? [] : state.suggestions };
    else if (path.endsWith("/plugins"))
      data = { api_version: 1, version: 1, items: manifests };
    else if (path.endsWith("/compute"))
      data = {
        ready: false,
        mode: "unavailable",
        compute_mode: "server",
        connected: false,
      };
    else if (path.endsWith("/snapshot"))
      data = {
        utterances: [
          {
            utterance_id: utteranceId,
            session_id: sessionId,
            start_ms: 1000,
            end_ms: 3000,
            person_id: aliceId,
            character_id: null,
            status: "FINAL_ASR",
            category: "IN_CHARACTER",
            text: proposal.body,
            raw_text: proposal.body,
            revision: 1,
            worker_revision: 1,
            needs_review: false,
            overlap: false,
            speaker_confidence: 0.98,
            sources: [],
            superseded_by: null,
          },
        ],
        older_cursor: null,
        total_visible: 1,
        session_seq: 1,
      };
    else if (path.endsWith("/tickets")) data = { ticket: "ui-fixture-only" };
    else if (path.endsWith("/scenario"))
      data = {
        scenario: { id: docId, title: "Le phare" },
        version: 1,
        confirmed_scene_id: scene.id,
        completed: [],
        current_scene: scene,
        scene_origin: "confirmed",
        scenes: [scene],
        upcoming: state.upcoming,
        passages: [],
        transcript_sources: [],
      };
    else if (
      path.endsWith("/scenarios") ||
      path.endsWith("/documents") ||
      path.endsWith("/private-messages")
    )
      data = { items: [], unread: 0, next_before: null };
    else if (path.endsWith("/knowledge")) data = { base: null, items: [] };
    else if (
      path.endsWith("/knowledge/bases") ||
      path.endsWith("/invitations") ||
      path.endsWith("/retained-audio") ||
      path.endsWith("/consents/me")
    )
      data = [];
    else if (path.endsWith("/consents/policy")) data = { scopes: {} };
    else if (path.endsWith("/sessions/" + sessionId)) data = session();
    else
      return route.fulfill({
        status: 404,
        json: { detail: "Unconfigured UI fixture " + path },
      });
    await route.fulfill({ json: data });
  });
  return {
    sessionId,
    gmId,
    aliceId,
    bobId,
    requests,
    notes,
    state,
    setViewer: (id: string) => {
      viewer = id;
    },
    failNextHelp: () => {
      failure = true;
    },
  };
}
