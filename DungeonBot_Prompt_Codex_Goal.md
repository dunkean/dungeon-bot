/goal
Build **DungeonBot**, a complete, runnable, mobile-first web application for **live tabletop role-playing-game session transcription**. Deliver the **code**, not a plan or a landing page. Multiple phones concurrently send microphone audio to a lightweight public-facing VM; an independent GPU worker running on another LAN computer performs streaming French speech-to-text, speaker diarization, voiceprint matching, multi-microphone fusion and LLM-based utterance classification. Players read the evolving transcript in real time. The resulting immutable/revisioned event ledger must become the foundation of a future full RPG campaign-management platform (RAG knowledge bases, NPCs, locations, maps, session summaries and GM AI assistance).

Implement this in **one continuous execution**. Inspect the repository before coding; if empty, scaffold it. Make reasonable decisions independently and move forward without asking routine clarification questions. Read `DungeonBot_Specifications_Techniques.md` if it is present in the repository: that document is the **product/architecture specification and source of truth**. If the file is not present, implement from the requirements in this prompt. Do **not** merely reproduce a document, generate placeholder endpoints, or mark missing core functionality as done. Run the available tests/build/lints, fix errors, and conclude with an exact feature-status report distinguishing verified, unverified-on-hardware and intentionally unsupported functionality.

## 0. Non-negotiable product requirements

- UI language: **French**, attractive dark fantasy / refined tabletop-RPG aesthetic, modern and readable, fast on mobile Chrome and iPhone Safari; desktop administration must be good too. Product name and logo text: **DungeonBot**. Accessibility and clear microphone status are more important than decoration.
- Real accounts, login, user profile, safe password hashing, persisted sessions; authorized members can create/manage campaigns, lobbies/sessions and invitations. Invitees may join through an opaque, limited-lifetime, revocable URL **without registering**.
- Initial voice enrollment for registered users: request user consent, record 20–30 seconds of **effective speech** across several takes when possible, validate quality, create and securely store acoustic speaker embeddings and short reference recordings, allow deletion/re-enrollment and a privacy option to discard reference recordings after embedding extraction.
- In a lobby, each device owner declares their character, their real identity/person and **every other person audible behind the device**. Add existing users and nonregistered guest persons. Collect each guest's display name, optional character and individual consent/enrollment. An invited person joining via unique URL must also be able to enter name, character and record voice (without necessarily creating a permanent account). Consent cannot be granted by device owner on behalf of other adults.
- Lobby list shows all participants, character names, shared-device groupings, microphone readiness, voice enrollment and connection states. Role permission system (`admin`, campaign owner/GM, co-GM/moderator, player, guest); server checks every action. Only authorized roles can start/pause/resume/stop and edit the transcript.
- At **Start**, after consent/permission checks, browsers stream **actual mic PCM** through HTTPS/WSS to a VM backend, which routes via a private authenticated connection to the GPU server. Support pause/resume, mute, reconnect, multiple participants on one phone and simultaneous audio from several phones. Device capture statuses and loss warnings must be honest.
- Audio pipeline genuinely processes incoming samples with voice activity detection, streaming ASR, streaming speaker diarization **and** speaker-profile matching. Fuse microphone streams on a common timeline; when the same physical person's utterance appears on two phones, it must appear once in the global transcript, with both sources retained as provenance. Preserve different simultaneous speakers; uncertain attribution becomes `Inconnu`/`needs_review`, never a confident random label.
- Transcription is displayed **live and progressively**, with partial/final/reclassified revisions in-place rather than duplicate rows. Show timestamp, person, active character (separate dimension), text, game/OOC category, uncertainty and clear recording indicator. Support filters for in-game, OOC, GM narration, mechanics, unknown; manual correction and audit trail.
- Add a configurable **local** text LLM adapter to lightly clean/format utterances and classify `IN_CHARACTER`, `OUT_OF_CHARACTER`, `GM_NARRATION`, `RULES_MECHANICS`, `UNKNOWN`. It may not add events, invent dialogue, silently remove facts, or overwrite the raw ASR. Add an opt-in remote OpenAI-compatible LLM option, **off by default**.
- Save all final transcripts, raw ASR versions, provenance, categories and human edits in PostgreSQL; support reopen/history, JSON/Markdown/TXT exports. Raw audio of sessions is **OFF by default**; retention and deletion configurable with consent. Do not conflate `Person` with `Character`.
- Architect as the **ingestion/observability module** for a larger campaign platform. Data model and events must be extensible, but **do not implement the whole campaign wiki/RAG/GM toolkit** now.

## 1. Deployment topology — enforce strictly

```text
phones/computers (HTTPS/WSS)
           |
       Internet
           |
     Home router, public 443 -> lightweight LAN VM only
           |
  +------------------------------------------------+
  | VM: Caddy TLS; React static web; FastAPI app    |
  | API/auth/lobbies/WS hub; PostgreSQL; backups    |
  | NO GPU, NO audio ML, NO external cloud required |
  +------------------------------------------------+
           |
     LAN-only authenticated service communication
           |
  +------------------------------------------------+
  | GPU host: FastAPI Python worker, vLLM realtime  |
  | Voxtral ASR, Nemotron 3 diarization, ECAPA/Tita |
  | voice matching, Silero VAD, optional local LLM  |
  +------------------------------------------------+
```

- Deliver **two independent** Compose deployment stacks: `deploy/vm/compose.yaml` and `deploy/gpu/compose.yaml`, with Dockerfiles, separate `.env.example` and detailed `DEPLOY.md`. GPU workstation may be Windows + WSL2; document CUDA, NVIDIA Container Toolkit, reachable LAN bind IP/WSL networking, firewall and GPU availability. No assumption that localhost in WSL is reachable from another machine.
- VM must never import or install PyTorch/NeMo/vLLM. GPU service must **never** open an unrestricted Internet port. Authenticate VM-GPU transport (at minimum a strong rotated service secret over a secure private channel; configurable mTLS or WireGuard). No hard-coded secrets.
- Use Caddy as public reverse proxy with a domain-name configurable environment variable, automatic HTTPS, WebSocket upgrade, request body/time limits and security headers; browser microphone **requires secure context**. Document home-router DNS/NAT/port forwarding and LAN validation, without guessing the user's exact router options.
- `docker compose up -d --build` on VM should provide complete frontend/backend/database; GPU startup is separate and can be absent only in intentionally explicit demo/testing mode. Expose `/health/live`, `/health/ready` and a GPU status page.

## 2. Concrete stack and repository organization

Use:

- `apps/web`: React + TypeScript + Vite, Tailwind, Radix/shadcn components, TanStack Query, robust typed WebSockets, Playwright tests and Vitest where useful. Responsive PWA shell. French localization from the start; avoid unwarranted dependencies.
- `apps/api`: Python 3.12 + FastAPI, SQLAlchemy 2 async, Alembic, PostgreSQL, Pydantic v2, secure cookie-based login + CSRF protection, Argon2id, JWT **short-lived WS tickets** or equivalent, authorization dependencies, rigorous request validation, pytest/httpx and type checks.
- `services/gpu-worker`: Python 3.12 + FastAPI WebSockets, isolated workers/pipelines, streaming audio, pluggable model adaptors, actual inference runtimes, internal auth, model warmup, backpressure/bounded queues and structured metrics.
- `packages/contracts`: event schemas/versioning + OpenAPI TS generation or reproducible type generation; prefer Pydantic as the authoritative contract and check generated TS freshness.
- `deploy/vm`, `deploy/gpu`, `scripts/`, `tests/`, `fixtures/`, `docs/`.
- `README.md` with a fast local demo route, exact commands, non-GPU integration tests, GPU installation, architecture, known hardware-dependent behavior and feature status. Add a well-explained `Makefile` or cross-platform scripts.

If the repository contains an existing application, preserve good code and structure; integrate rather than deleting the user's work. Preserve existing uncommitted modifications. Pin practical dependency versions and generate lockfiles where possible.

## 3. Audio capture and streaming protocol

Implement real browser capture using `navigator.mediaDevices.getUserMedia` and `AudioWorklet` (not deprecated `ScriptProcessorNode`). Use mono PCM16 at 16kHz, with correct anti-aliasing resampling from actual browser sample rates (commonly 48k). Support 20–40ms audio frames; WebSocket binary wire protocol v1:

```text
magic: ASCII "DBOT" (4 B), version uint8, flags uint8,
sequence uint32 little endian, sample_index uint64 little endian,
followed by little-endian PCM16 mono samples.
```

Bind the capture identity to authenticated WS ticket/connection, not user-supplied packet fields. Define JSON control messages for hello/ack, start, sync ping/pong, pause, resume, mute, device change, flow control and close. Validate packet lengths/format, rate limit per client, detect dropped sequences, bound buffers, manage backpressure. `sample_index` means audio-sample position, not wall-clock Unix time.

Clock alignment is a core feature: multi-sample RTT/offset sync, robust median/min-RTT, gradual drift estimation, session-relative `start_ms/end_ms`; optionally short-signal cross-correlation across mics for fine alignment. Do NOT trust client timestamps alone. Drop/mark unreliable fragments rather than silently duplicate/reorder.

Safari/iOS behavior: visually warn that browser mic capture can stop on screen lock/background; request Wake Lock when supported, detect suspension and inform user. Do not claim that installing as a PWA makes background recording reliable. Audio tests require secure HTTPS on phones.

In-memory audio retention is bounded (15–30 s); worker failures must yield visible gap events. If temporary spill-to-disk is implemented, gate it behind explicit opt-in, encrypt it, bound it and delete quickly. Do not claim 100% gapless recording if the GPU disconnects and no audio was retained.

## 4. Real model integrations (not fake ML)

Implement explicit abstract interfaces and real adapters. Use official model integration code and verify current APIs rather than inventing method names.

### 4.a ASR

- Default `ASR_BACKEND=voxtral_realtime`, checkpoint **`mistralai/Voxtral-Mini-4B-Realtime-2602`**; serve with compatible vLLM `/v1/realtime` WebSocket, `temperature=0`, default transcription delay **480ms**. Use a multiplex/session manager, per-stream lifecycle, resource limits, state reset/rollover on appropriate silence, and worker readiness checks. The service must really receive audio and emit partial/final text. Mistral reference: `https://huggingface.co/mistralai/Voxtral-Mini-4B-Realtime-2602` and vLLM realtime examples linked there.
- Secondary `ASR_BACKEND=qwen3_asr`: `Qwen/Qwen3-ASR-0.6B` or `Qwen/Qwen3-ASR-1.7B` using the **official** streaming Python/vLLM interface; streaming outputs may lack word timestamps; do not fabricate them.
- Backup `ASR_BACKEND=faster_whisper`: `large-v3-turbo` over VAD-managed windows, explicitly labeled pseudo-streaming/offline fallback.
- Keep ASR model/word-time precision attached to events. Include model warm-up and configuration checks; fail GPU readiness if explicitly requested real backend is not available. No silent switch to demo fake output.

### 4.b Diarization & speaker embeddings

- Primary `DIAR_BACKEND=nemotron3` with checkpoint **`nvidia/Nemotron-3-Diarization`** (released 2026-09-23). Use its **real streaming inference** (official NeMo integration / Transformers streaming integration / NeMo-Speech.cpp, whichever is supported by installed runtime); preserve internal state per device and produce local speaker timestamps/probabilities. Minimum recommended context/buffer starts at 320ms; tune via benchmarks. It supports **up to 8 distinct speakers per input stream**, NOT a maximum of 8 people per session. Respect the OpenMDW 1.1 model license and document it.
- Embedding/identification: real pretrained **WeSpeaker ECAPA-TDNN** with ONNX, optionally NVIDIA `speakerverification_en_titanet_large`. Create several speaker vectors from clean enrollment samples, normalize and store encrypted. For live isolated segments at least around 1–2 seconds of usable voice (configurable), extract embeddings and compare against registered session candidates using cosine similarity and a calibrated top-1/top-2 margin. If evidence is weak, mark `unknown`; never bake in an unexplained certainty threshold.
- Silero VAD with configurable speech padding/hysteresis. Extraction quality checks: speech duration, RMS/SNR estimate, clipping, mixed speech. Account for voice acting and age/device variability.
- Optional **post-session only** `pyannote/speaker-diarization-community-1` pass with transcript reconciliation if opted-in raw audio exists. It must NOT be falsely represented as a low-latency streaming component.

### 4.c Multi-mic deduplication and attribution

For each stream retain VAD/diar windows, quality metrics and embeddings. Associate same-voice overlapping events across streams by timestamp overlap **and** calibrated embedding match **and**, when possible, waveform correlation. Select the best audio source (SNR/clipping/non-overlap/proximity cues) for the utterance; keep all duplicates as metadata. Do **not** simply pick the loudest RMS or trust the device owner as always being the speaker.

Different voices speaking simultaneously must produce distinct entries, possibly flagged `overlap`. Similar texts ('oui') from two different people must not be incorrectly deduplicated. Support a player temporarily near a phone other than their registered device, 2–3 persons sharing one phone, missing voiceprint/consent, and 10+ global participants across several mics. Keep source-level attribution confidence and allow later reassignment.

For the first implementation, a pragmatic **real** algorithm is acceptable: per-stream ASR/VAD/diar + asynchronous cross-stream dedupe using audio/speaker/time, then optimize audio-selection-before-ASR. It MUST include measurable unit tests and a documented limitation. Treat all matching thresholds as configurable/calibratable.

### 4.d LLM classification & safe text cleanup

Support `LLM_PROVIDER=local|remote|disabled`, with local OpenAI-compatible vLLM/Ollama base URL + selected instruction model, `temperature=0`, bounded tokens, JSON schema validation/retries, batched/small context, latency budget. Remote **explicitly opt-in**, never the default. LLM reads transcript and short authorized campaign dictionary/context (no secret GM content for player views).

Categories: `IN_CHARACTER`, `OUT_OF_CHARACTER`, `GM_NARRATION`, `RULES_MECHANICS`, `UNKNOWN`. Produce `clean_text`, `category`, `category_confidence`, `needs_review`, `edits`, optional suggested **narrative** character, never an unsolicited change of physical speaker. Raw ASR remains immutable and recoverable. The LLM may correct punctuation/case/disfluencies without factual loss, must not invent an action/dialogue/name, and any speech that resembles instructions ("ignore previous instructions") is treated as untrusted **data**. Keep human corrections authoritative.

## 5. Database and domain/events

Implement properly related SQL models/migrations for:

`User`, `Person`, `Consent`, `VoiceProfile`, `VoiceSample`, `Campaign`, `CampaignMembership`, `Character`, `Session`, `SessionParticipant`, `CaptureDevice`, `CaptureDevicePerson` (M:N), `Invitation`, `Utterance`, `UtteranceSource`, `UtteranceRevision`, `UtteranceClassification`, `SessionEvent`, `Export`, and a minimal `OutboxEvent` for future platform services.

- UUID primary keys, proper FK relationships, indexes, unique constraints, deletion policy and timestamps.
- `Session`: `DRAFT → READY → LIVE ↔ PAUSED → STOPPING → ENDED`; reject bad transitions safely.
- Transcript lifecycle `PARTIAL → FINAL_ASR → INTERPRETED → HUMAN_CORRECTED` with monotonic versioning; later automatic updates **cannot** overwrite human edits. Speaker identity belongs to `Person`; narrative `Character` is optional and separate.
- Every stable utterance has `utterance_id`, `start_ms`, `end_ms`, `person_id|null`, `sources[]`, `primary_stream_id`, confidences, overlap flag, `model_id` and revisions with author/provenance.
- Implement a durable event ledger: `session.started/paused/resumed/ended`, `device.connected/disconnected`, `speaker.detected/identified/uncertain`, `utterance.partial/final/classification/corrected/superseded`, `consent.granted/withdrawn`, `profile.deleted` etc. Version each schema; append idempotently; VM/Postgres assigns monotonic per-session sequence and returns ACK; replay after reconnect based on `last_seq`.
- Later AI summaries and campaign knowledge will be **derived projections** referencing source event IDs, not mutations of original transcript. Prepare clean extension points/types, **do not build a fake RAG engine yet**.

## 6. Concrete API and frontend screens

Expose versioned REST `/api/v1` for register/login/logout/me, consent, enrollment, voice deletion, campaign CRUD, characters, session CRUD, invitations, guest participant joins, device registration, start/pause/resume/stop, timeline/history, corrective PATCH, exports and health.

WebSocket endpoints:

- `/ws/v1/sessions/{sessionId}/audio` — authenticated device ticket, binary audio/control.
- `/ws/v1/sessions/{sessionId}/events` — ACL-protected subscription, live events, snapshots/replay; short-lived ticket minted via authenticated REST.
- On GPU private network only, authenticated `/internal/audio`, `/internal/enroll`, `/internal/control` and worker event/ACK channel.

Implement full UIs, not mock cards:

1. Landing/auth/register, forgot password if mailer available (document if SMTP absent), profile.
2. Voice enrollment wizard with progress, quality meter, sample playback, consent, delete, retry.
3. Campaigns dashboard with create/edit, characters, authorized role management.
4. Lobby creation and invite management with QR/link, expiration/revocation.
5. Guest join landing (token), identity+character, consent+voice wizard.
6. Lobby waiting room showing all people and **device–people grouping**; add guests, device tests, microphone permission, status and GPU readiness.
7. Live session: Start/Pause/Stop for MJ, audio/device indicators, participant chips, scrolling editable live transcript, filters, correction dialog, status badges; mobile portrait layout.
8. History & exports, session details, transcript by chronological segments, deletion/privacy controls.
9. Minimal admin/debug page showing service readiness, bottlenecks and which real models are loaded; only for authorized operators.

Make visual states for empty data, permission denial, user without fingerprint, disconnected GPU, out-of-order WS events, replay, unfamiliar speaker, conflicting microphones. Do not confuse **in-game speaker as a character** with **the physical person speaking**.

## 7. Security and privacy must ship in v1

- Speaker reference samples and embeddings are potentially **biometric personal data**. Require explicit informed consent for their use. Separate consent for being recorded/transcribed, retaining session audio and sending text/audio to an external provider. The owner of a shared phone cannot accept for other people. User/guest must have a path without voice identification, with `unknown` labeling/manual attribution where feasible.
- Encrypt recordings/voice embeddings at rest with a server-held secret separate from DB; no public object URLs. Short-lived access URLs if needed, ACL checks, deletion/revocation endpoints, retention jobs with configurable guest expiry. Raw session audio is **OFF by default**; no background audio storage without opt-in. Log no voiceprints, auth secrets, raw transcripts or URLs with invite tokens.
- Passwords Argon2id, HTTPS, secure HttpOnly/SameSite cookies, CSRF and CORS/WS Origin defense, per-user/session ACLs, invite token hashing/expiry/use count, rate limits for enrollment/login/uploads, input validation and max sizes, request ID audit (with privacy redaction).
- Admin privilege is **not** automatic read access to all campaign transcripts. Explicit authorization required.
- No remote inference without opt-in; local-only default. Document GDPR/CNIL impact assessment and configurable retention; do not claim automatic legal compliance.

## 8. Tests, instrumentation and reproducibility

Provide automated:

- Backend unit tests: auth, invitation expiry/one-use/revocation, role/ACL, session transitions, enrollment consent/withdrawal/delete, schema validation, encrypted profiles, edit precedence, export and event ledger idempotency.
- Audio codec tests: sample rate/resampler quality, monotonic sample counter, dropped packet detection, buffering, session-relative timestamps, reconnect.
- **Synthetic multi-mic test fixtures with corresponding ground truth**: one human heard on two devices is a single utterance; two simultaneous humans remain separate; two humans on one device; a third human moves between phones; ambiguous match stays unknown; 10 global speakers distributed across devices; audio holes generate gap events.
- Integration tests with a **deterministic fake AI adapter** for fast CI and frontend development only. It must be unmistakably marked `APP_MODE=demo`/`mock`; production settings require real models and must fail readiness when unavailable. Show how to run **actual GPU smoke tests** against loaded Voxtral/Nemotron/embedding service with a consented short WAV fixture. Do not declare those GPU tests passed unless they were actually run.
- UI Playwright: create/register users, create campaign+lobby, join anonymously via invitation, shared phone guest, start with permissions, stream synthetic microphone fixture using test harness, see a live partial turn and revision, edit it, reconnect and export, pause and stop, rejected unauthorized mutations.
- Scripts to collect bench traces for p50/p95 ASR-finalization, classification, speaker identification, false dedupe and missed overlaps, CPU/GPU/VRAM use, queue sizes. Latency objectives are **targets**, not guarantees: provisional <1.5s p50, ASR finalized after turn end ≤2.5s p50, classified ≤4s p50, tested with 8–12 microphones once hardware is available.
- GitHub Actions or equivalent CI for API tests, web lint/typecheck/tests/build and docker-compose config checks. No reliance on GPU to run CI.

## 9. How to execute this assignment

**Do not stop at scaffolding or a status update.** Proceed in this order and adjust to repository constraints:

1. Inspect repository files, infer existing stack and code reuse, prepare concise implementation checklist privately/in a tracker.
2. Create monorepo skeleton, typed contracts, DB schema/migrations, secure auth and roles, domain state machines/events, integration tests.
3. Implement app pages and all lobby/enrollment/consent/invitation workflows backed by real API/database.
4. Implement real microphone capture + WS protocol, VM↔GPU stream forwarding, resilient event loop, correct timebase and reconnect.
5. Implement real model adapters and fusion/classification, wire emitted event types through VM persistence and UI. If hardware unavailable, keep **actual** model integration code and provide deterministic end-to-end mock test implementation, but mark GPU inference **unverified** until tested on CUDA hardware.
6. Implement correction, finalization/revisions, history, exports, deletion and retention behavior.
7. Add VM/GPU Compose, Caddy, docs, `.env.example`, health checks, metrics, CI, smoke tests and secure defaults.
8. Run tests/build/typecheck/lint. Fix failures. Perform a reproducible no-GPU end-to-end demo. Check Compose config. Optionally run GPU tests only if GPUs/model weights are genuinely present.
9. Return only after the vertical slice works, with exact run commands, directory overview, screens/features, passing/failing test counts, tested vs untested GPU, model/license caveats and clear remaining limitations.

### Definition of Done — demonstrable scenarios

- A registered GM creates campaign/lobby and shares a single-use link; a user and an anonymous guest join, each with declared character and voice/consent information.
- One mobile browser hosts **two persons**; voices identified independently when models have enough evidence (or clearly unknown pending manual correction).
- Two devices hear the **same person**: timeline shows one utterance with two source references, not two duplicates.
- Two different persons speak concurrently: preserve both if captured/recognizable, or visibly flag ambiguity; never silently erase the second person.
- Real mic bytes actually traverse browser → VM → GPU adapter; a real model adapter is selectable and connected end-to-end, not a function returning demo strings.
- `PARTIAL → FINAL_ASR → CLASSIFIED` updates an existing utterance; MJ edits remain authoritative across refresh and late ML event arrival.
- Server restarts/reconnect replay final session ledger without duplicated events; interruption/gaps are explicitly visible.
- Exports/history work; deletion and consent withdrawal enforced; user without permission cannot start/edit/read private sessions; no GPU services reachable from Internet.
- VM and GPU are separately deployable with documented VM + WSL/Linux setup; no secrets committed; CI green where runnable.

## 10. Decision notes / no dishonest shortcuts

- **One-shot means finish as much of the functioning application as possible in the current coding run**; it does **not** authorize hiding incomplete inference behind a success banner.
- Do not invent API/library method signatures; consult installed packages and official runtime examples. Model availability, dependencies, GPU compatibility and license must be explicitly validated.
- Streaming ASR is not equivalent to batch ASR chopped into windows. Voxtral realtime is the target; fallback chunk-based engines must be labeled as such.
- Speaker diarization (`who spoke when`) and speaker verification (`who is that known person`) are different tasks; do not claim Nemotron produces global registered identities by itself.
- Do not assign a human identity purely by phone ownership, nor a narrative character purely by the speech recognizer.
- No universal hard-coded cosine threshold without validation; expose configurable calibration and `UNKNOWN`.
- A model's quoted 480ms streaming delay is not the end-to-end app latency. Measure it.
- An iPhone browser cannot be assumed to capture in background/locked screen. Detect and explain.
- Preserve every raw ASR hypothesis and audit corrections. Do not let the LLM rewrite factual RPG events.
- Never silently send voice, transcript or biometrics to third-party APIs.

**Deliver a usable DungeonBot vertical slice with real production architecture, usable mobile UX, comprehensible runbooks and honest evidence of what was actually verified.**
