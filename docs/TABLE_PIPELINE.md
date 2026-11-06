# Table pipeline (multi-phone) — design and interfaces

Status: implementation spec (2026-11-03). This document is the contract between the worker table
core, the ASR scheduler, the curation batcher, the worker/API integration and the web console.
Everything here is local-first: phones -> VM (HTTPS) -> PC host (RTX 3090) -> events back to the VM.

## 1. Why

Measured on simulated tables (SUMM-RE, `scripts/eval_table.py`, `scripts/asr_oracle.py`):
- the legacy path runs diarization + VAD + Whisper on EVERY phone and fuses afterwards: 4 phones
  already cost 0.6-0.85 s of GPU per second of audio; 6-7 phones will not keep up;
- every phone hears everybody: one sentence was transcribed N times, then fused (22-43 % duplicate
  speech time remained after the text-based fusion);
- Whisper WER: 17 % clean headset, 31 % on the speaker's own phone (clean layout), 36.5 % messy;
  choosing the right phone matters (oracle choice 26-27 %);
- voiceprints are reliable (0 wrong attributions at cosine 0.55, margin 0.10) but only cover
  2-21 % of the turns (short turns, character voices).

## 2. Principle

Cheap signals on all phones, expensive inference on the 2-3 best phones only.

```
phones (N) --20 ms PCM--> per-phone ring (session timeline, RAM only)
                │
                ├─ every frame, every phone (CPU, cheap): level dB, noise floor, VAD
                │
                ├─ presence model  (people × phones gain matrix, learned online)
                │      frame levels on all phones -> who is speaking (0..k people, overlaps)
                │
                ├─ segmenter: one open track per active speaker on the COMMON timeline
                │      track closes after the speaker's own silence; split on the best pause
                │
                ├─ for each closed track: pick best phone (+ alternatives within X dB)
                │      ASR jobs -> scheduler (priorities, concurrency, backlog shedding)
                │
                ├─ identity: voiceprint (best phone audio) × presence posterior × owner prior
                │
                ├─ utterance.final (raw text, immediately) with alternatives in metadata
                │
                └─ curation batcher (Haiku by default): small batches, one conversation,
                       corrected text + speaker fix + in/out of game -> utterance.classification
```

Rules questions by button bypass all of this: phone PCM -> `/internal/transcribe` (priority 0)
-> text -> knowledge agent (RAG) with the selected tier.

## 3. Modules and ownership

| Path | Content |
|---|---|
| `packages/contracts/dungeonbot_contracts/table_tuning.py` | **done** — `TableTuning`, presets, `tuning_schema()` |
| `services/gpu-worker/dungeonbot_worker/table/ring.py` | per-phone ring buffer on the session timeline |
| `services/gpu-worker/dungeonbot_worker/table/levels.py` | frame level, noise floor, VAD wrapper |
| `services/gpu-worker/dungeonbot_worker/table/presence.py` | presence model (gain matrix, frame estimation, learning, calibration rows) |
| `services/gpu-worker/dungeonbot_worker/table/segmenter.py` | speaker tracks, splits, phone selection |
| `services/gpu-worker/dungeonbot_worker/table/identity.py` | voiceprint × presence fusion |
| `services/gpu-worker/dungeonbot_worker/table/engine.py` | `TableSession` orchestration, events, status, trace |
| `services/gpu-worker/dungeonbot_worker/table/scheduler.py` | `ASRScheduler` (priority queue, shedding, metrics, GPU stats) |
| `services/gpu-worker/dungeonbot_worker/adapters/whisper_table.py` | `TableWhisper`, `MockTableASR`, prompt builder, hallucination filter |
| `services/gpu-worker/dungeonbot_worker/curation.py` | `CurationBatcher` (batched LLM curation) |
| worker `main.py`, `pipeline.py`, `config.py`, local-host `bridge.py` | integration |
| `apps/api/dungeonbot/table.py` (+ realtime, domain, knowledge, schemas) | tuning/status/calibration/voice-question routes |
| `apps/web/src/TableConsole.tsx`, `Calibration.tsx`, `VoiceQuestion.tsx` | admin console, calibration, push-to-talk |
| `scripts/replay_table.py` | offline replay of simulated tables through `TableSession` |

Constraints for every module:
- numpy only in `table/*` (no scipy: the test venv does not have it), pure Python elsewhere;
- never log audio, transcripts or embeddings; never write audio to disk;
- all buffers bounded; erase/revoke must purge them;
- French user-facing strings, English code/comments.

## 4. Shared data types (Python)

Defined in `table/types.py` (owned by the table-core agent, imported by everyone):

```python
@dataclass
class Alternative:
    stream_id: str
    text: str
    level_db: float            # speech level of the track on this phone (dBFS)
    snr_db: float              # level above this phone's noise floor
    avg_logprob: float | None  # Whisper, None if not transcribed
    no_speech_prob: float | None
    filtered: str | None = None   # hallucination filter reason, text then ""

@dataclass
class SpeakerCandidate:
    person_id: str | None      # None = unattributed speech
    probability: float         # posterior in [0, 1]
    source: str                # "presence" | "voiceprint" | "presence+voiceprint" | "owner" | "calibration"

@dataclass
class CurationItem:
    utterance_id: str
    source_revision: int       # revision of the utterance.final this item was built from
    start_ms: float
    end_ms: float
    text: str                  # raw text chosen for utterance.final
    alternatives: list[Alternative]
    speakers: list[SpeakerCandidate]   # sorted, best first, at most 3
    person_id: str | None      # attribution published with utterance.final
    overlap: bool
    created_monotonic: float   # time.monotonic() when the final was published

@dataclass
class CurationResult:
    utterance_id: str
    source_revision: int
    clean_text: str
    category: str              # dungeonbot_contracts.Category value
    confidence: float
    needs_review: bool
    person_id: str | None      # may differ from the item (only among item.speakers)
    speaker_changed: bool
    discard: bool              # duplicate / noise / unusable: kept in raw, hidden by default in UI
    model_id: str
    edits: list[str]
```

## 5. ASR scheduler and Whisper backend

```python
# adapters/whisper_table.py
class TableWhisper:
    model_id: str                         # "faster-whisper:<model>/<compute_type>"
    def __init__(self, model: str, compute_type: str, num_workers: int, language: str | None,
                 device: str = "cuda"): ...
    def transcribe(self, audio: np.ndarray, *, prompt: str | None, beam_size: int,
                   temperature_fallback: bool, word_timestamps: bool) -> RawASR: ...   # sync, thread-safe up to num_workers
class MockTableASR:  # same interface, deterministic text (tests / demo), no torch import
def build_prompt(mode: str, *, names: list[str], characters: list[str], dictionary: list[str],
                 speaker_context: str | None) -> str | None     # <= ~200 tokens, truncates cleanly
def hallucination_reason(text: str, avg_logprob: float | None, no_speech_prob: float | None,
                         audio_s: float, *, no_speech_drop: float, logprob_drop: float) -> str | None

@dataclass
class RawASR:
    text: str
    segments: list[tuple[float, float, str, float, float]]   # start_s, end_s, text, avg_logprob, no_speech_prob
    words: list[tuple[float, float, str, float]] | None      # start_s, end_s, word, probability
    avg_logprob: float | None                                 # duration-weighted over segments
    no_speech_prob: float | None                              # max over segments
    language: str | None
```

```python
# table/scheduler.py
PRIORITY_VOICE_QUESTION, PRIORITY_FINAL, PRIORITY_ALTERNATIVE, PRIORITY_PARTIAL = 0, 1, 2, 3

@dataclass
class ASRJob:
    audio: np.ndarray            # float32 mono 16 kHz
    priority: int
    session_id: str | None
    prompt: str | None = None
    beam_size: int = 1
    temperature_fallback: bool = False
    word_timestamps: bool = False
    hallucination_filter: bool = True
    no_speech_drop: float = 0.6
    logprob_drop: float = -1.0
    label: str = ""              # metrics only ("final", "alt", "partial", "voice")

@dataclass
class ASRResult(RawASR):
    filtered: str | None         # reason if the filter removed the text (text is then "")
    model_id: str
    queue_ms: float
    run_ms: float
    audio_s: float

class ASRDropped(Exception): ...      # job shed because of backlog or superseded

class ASRScheduler:
    def __init__(self, backend_factory: Callable[[str, str, int], Any], *, model: str,
                 compute_type: str, concurrency: int, language: str | None): ...
    async def start(self) -> None                  # loads the backend in a thread
    async def submit(self, job: ASRJob) -> ASRResult   # awaits; raises ASRDropped
    def backlog_ms(self, session_id: str | None = None) -> float   # queued + running audio
    def shed(self, *, max_backlog_ms: float) -> int    # drops priority 3 then 2 until below
    def cancel_session(self, session_id: str) -> None  # erase: drop queued jobs of a session
    async def reconfigure(self, *, model: str, compute_type: str, concurrency: int) -> None
        # loads the new backend in a thread while the old one keeps serving, then swaps
    def metrics(self) -> dict    # see status "asr" block (section 9)
    def gpu(self) -> dict | None # cached nvidia-smi sample (<= every 5 s, in a thread, never blocks)
    async def close(self) -> None
```

Priority order is strict (0 before 1 before 2 before 3; FIFO inside a priority). Concurrency =
number of jobs running at once (= Whisper `num_workers`). Shedding is triggered by the table
engine on each tick with `asr_max_backlog_ms`.

## 6. Curation batcher

```python
class CurationBatcher:
    def __init__(self, session_id: str, client: "LLMClient | None",
                 publish: Callable[[CurationResult], Awaitable[None]],
                 tuning: TableTuning): ...
    def update_tuning(self, tuning: TableTuning) -> None
    def update_context(self, *, roster: list[dict], dictionary: list[str]) -> None
    def add(self, item: CurationItem) -> None          # sync, never blocks
    def supersede(self, utterance_id: str) -> None     # drop a pending item
    async def start(self) -> None ; async def flush(self) -> None ; async def close(self) -> None
    def forget(self) -> None                           # erase: drop history and pending
    def metrics(self) -> dict                          # see status "curation" block
```

Flush policy: send when (a) `cur_batch_max` items pending, or (b) the newest item is older than
`cur_idle_ms` (table went quiet), or (c) the oldest pending item is older than `cur_max_wait_ms`.
At most one call in flight per session; items arriving meanwhile go to the next batch.
One LLM call per batch with: system prompt (rules, roster with person ids/names/characters/roles,
campaign lexicon: stable -> cached), the last `cur_context_lines` curated lines, then the batch
(id, time, candidates with probabilities, up to `cur_alternatives` alternatives with level/logprob,
overlap flag). Output strict JSON list, one object per id. Validation: unknown ids ignored, missing
ids -> fallback result (raw text, UNKNOWN, needs_review), speaker only among the item's candidates
(else unchanged), `plausible_correction` against the union of alternatives. Budget:
`cur_budget_usd_per_hour` over a rolling hour from token usage (Haiku 4.5: $1 / $5 per M in/out,
Sonnet 4.6: $3 / $15; unknown model -> Sonnet prices) -> when exceeded, pause (fallback results)
and report `paused_budget`. `cur_mode == "off"` -> fallback results immediately (raw text).

## 7. TableSession (worker)

```python
@dataclass
class TableDeps:
    config: WorkerSettings
    embedding: EmbeddingBackend                 # .extract(float32) -> vector, .model_id
    vad_factory: Callable[[], VADStream]        # Silero per phone (.probability(512 samples))
    scheduler: ASRScheduler
    emit: Callable[[str, str | None, dict], Awaitable[None]]
        # emit(event_type, utterance_id, values) -> SessionPipeline builds the WorkerEvent dict
        # (revision, idempotency) and publishes it. values = WorkerEvent fields.
    next_revision_peek: Callable[[str], int]    # current revision of an utterance id (0 if none)
    curation_factory: Callable[["TableSession"], CurationBatcher | None]
    classify_fallback: Callable[[CurationItem], Awaitable[CurationResult | None]]
        # used when curation_factory returns None (local/legacy text processing)

class TableSession:
    def __init__(self, session_id: str, tuning: TableTuning, deps: TableDeps): ...
    # phones
    def add_phone(self, stream_id: str, owner_person_id: str | None) -> None
    def remove_phone(self, stream_id: str) -> None
    def set_phone_muted(self, stream_id: str, muted: bool) -> None
    def ingest(self, stream_id: str, sample_index: int, session_ms: float, pcm: bytes) -> None
        # sync and cheap (called from the stream consumer); pcm = PCM16 LE mono 16 kHz,
        # normally 320 samples (20 ms) but any length is accepted
    def gap(self, stream_id: str) -> None       # packet loss / clock discontinuity on a phone
    # people
    def set_people(self, *, roster: list[dict], candidates: list[dict], dictionary: list[str],
                   remote_opt_in: bool) -> None
    def revoke_person(self, person_id: str) -> None
    # control
    def update_tuning(self, tuning: TableTuning) -> dict   # {"applied": [...], "reconnect": bool}
    def calibration(self, op: dict) -> dict                # section 8
    async def start(self) -> None     # background tick task (every 100 ms)
    async def flush(self) -> None     # close open tracks, await ASR + curation
    async def close(self, *, erase: bool) -> None   # erase=True: purge everything, no more events
    def status(self) -> dict          # section 9
    def trace(self) -> dict           # debug_trace ring: per tick levels/presence/decisions, no audio/text
    async def publish_curation(self, result: CurationResult) -> None
        # given as `publish` to CurationBatcher (and used for classify_fallback results): checks
        # deps.next_revision_peek(utterance_id) == result.source_revision, then emits
        # utterance.classification (final values + interpretation + possibly corrected person_id)
```

`table/types.py` and `table/__init__.py` already exist (written by the planner); extend, do not
rename. `CurationItem.final_values` carries the published utterance.final values so the
classification event can repeat them.

Timeline: each phone maps its sample index to session ms (`DevicePipeline.to_ms`); frames are
20 ms slots `slot = round(session_ms / 20)`. The engine processes slots up to a watermark =
the latest slot reached by every phone that is not lagging more than `max_phone_lag_ms`; a lagging
phone is excluded from those frames (missing value), never blocks the others.

Per frame (all phones): level dBFS, noise floor (low percentile over `noise_window_s`), VAD prob
(Silero on 512-sample windows, or energy above floor by `energy_vad_db`), clipping.

Presence model (people P × phones M):
- `G[p, m]` = expected level (dB) of person p on phone m relative to p's best phone, with a
  confidence count. Prior: owner phone 0 dB, other phones `presence_prior_other_db`, prior count
  `presence_prior_strength`. People without phone: flat prior until calibration/learning.
- Calibration step (section 8) replaces the row with measured values (high count).
- Frame estimation (smoothed over `presence_smoothing_frames`): non-negative sparse fit of the
  per-phone speech power above noise as a sum of per-person contributions (`linear power =
  Σ_p s_p · 10^(G[p,m]/10)` with phone-gain absorbed), coordinate descent with L1
  `presence_l1`, only phones with VAD speech or SNR > 0. Active people: share of explained power
  ≥ `presence_active_share` and best-phone SNR ≥ `presence_min_snr_db`. Output per frame:
  posterior-like weights per person (+ "nobody").
- Learning: after a track is attributed with confidence ≥ `presence_learn_min_conf` and no
  overlap, update the person's row from the track's per-phone median levels (relative to max),
  rate `presence_learning_rate` (EMA), confidence +1. Learning from voiceprint-confirmed tracks
  when `id_learn_from_voiceprint`.

Segmenter (per active person, common timeline):
- open after `seg_min_speech_ms` of activity; close after `seg_silence_ms` of that person's
  inactivity (others may keep talking); pad `seg_pad_ms`;
- if a track reaches `seg_max_s`: split at the lowest-energy 20 ms frame (best phone) in the last
  `seg_split_search_ms`, continue with `seg_split_overlap_ms` of shared audio; the second ASR job
  uses word timestamps and drops words inside the shared region;
- tracks shorter than `seg_min_keep_ms` are dropped; speech that presence attributes to nobody
  (VAD on, no active person) becomes an anonymous track on the loudest phone if `seg_anonymous`.

Phone selection per track: rank phones by the track's median SNR (and calibrated relative level);
best = rank 1; alternatives = next phones with level within `asr_alt_max_gap_db` of the best, up
to `asr_streams` total. Raw text for `utterance.final`: if the person is identified and their
owner phone is among the transcribed ones -> owner phone text; else highest avg_logprob among
non-filtered alternatives (measured: best rule per layout).

Partials: every `asr_partials_ms` for the open track with the most recent activity, best phone
only, priority 3 (shed first). Emits `utterance.partial` with the track's utterance id.

Identity per track: embedding on the best-phone audio if speech ≥ `id_min_embedding_s` and not
overlap; scores against consented candidates and, if `id_session_styles`, session calibration
voiceprints (memory only). Decision = argmax of
`id_presence_weight · log P_presence(p) + id_voiceprint_weight · log P_voice(p)` where
`P_voice` = softmax of cosine scores (temperature 0.05) with a "none" option at
`id_voiceprint_min_cosine`; a voiceprint alone is accepted only with `id_voiceprint_margin`.
The owner prior is already inside presence. Confidence = normalized posterior of the winner.

Events (via `deps.emit`; all WorkerEvent fields):
- `utterance.partial`: start_ms, end_ms, text, sources [best phone], primary_stream_id,
  model_id, overlap, needs_review=True, metadata {"pipeline": "table"}.
- `utterance.final`: start_ms, end_ms, text, person_id, speaker_confidence, overlap,
  sources [one Source per transcribed phone; is_primary on the chosen one; snr_estimate],
  primary_stream_id, needs_review=True, model_id, timing_precision "segment",
  metadata {"pipeline": "table", "attribution": source, "alternatives": [Alternative as dict],
  "speakers": [SpeakerCandidate as dict], "timing": {"speech_end_lag_ms", "asr_queue_ms",
  "asr_run_ms"}, "split": {"part": n, "of_track": track_id} (when split)}.
- `speaker.identified` / `speaker.uncertain`: as legacy (person_id, start/end, confidence).
- `utterance.classification` (from curation): interpretation {clean_text, category,
  category_confidence, needs_review, edits}, person_id (possibly changed), all final values
  again, metadata {... final metadata, "curation": {"model", "speaker_changed", "discard",
  "latency_ms"}}. Only published if the utterance revision still matches `source_revision`.

## 8. Calibration (cold start)

The GM starts a calibration round from the console; every phone must be capturing. The API holds
the plan (participants × styles) and drives the steps; phones display who must speak.

Worker control op (`{"action": "calibration", "session_id": ..., "calibration": op}`):
- `{"op": "start_step", "step_id", "person_id", "style"}` -> window starts at the current
  watermark; while active, the segmenter attributes speech to that person (presence learning is
  frozen for others) and status shows live `speech_s`.
- `{"op": "end_step", "step_id"}` -> result `{"ok", "speech_s", "best_stream_id", "snr_db",
  "gains_db": {stream_id: dB relative to best}, "voiceprint": bool, "reason"}`; on success the
  person's presence row is set from the measured levels (confidence = prior × 4), and an
  embedding of the best-phone speech is stored as a session style voiceprint (memory only).
- `{"op": "cancel"}`; `{"op": "reset", "person_id": optional}`.
Styles: "player" (natural voice), "character" (character voice), "npc" (GM NPC voices).
Number of people and phones can differ: people without phone are calibrated the same way; phones
without owner are only columns.

## 9. Status JSON (`TableSession.status()`, served by `/internal/table/status`)

```json
{
  "session_id": "...", "pipeline": "table", "uptime_s": 0, "watermark_ms": 0,
  "tuning": {"...": "applied TableTuning"}, "reconnect_pending": false,
  "phones": [{"stream_id": "...", "owner_person_id": null, "connected": true, "muted": false,
              "level_db": -40.0, "noise_db": -60.0, "snr_db": 20.0, "speech": true,
              "lag_ms": 120, "gaps": 0, "clipping": 0.0}],
  "people": [{"person_id": "...", "name": "...", "character": null, "role": "player",
              "calibrated": ["player"], "voiceprint": true, "activity": 0.8, "speaking": true}],
  "presence": {"people": ["pid"], "phones": ["sid"], "matrix_db": [[0.0, -8.5]],
               "confidence": [[200, 200]]},
  "tracks": [{"track_id": "...", "person_id": null, "start_ms": 0, "duration_ms": 0,
              "best_stream_id": "...", "alt_stream_ids": [], "overlap": false}],
  "asr": {"model": "large-v3-turbo", "compute_type": "float16", "concurrency": 2,
          "reloading": false, "queued": 0, "running": 0, "backlog_ms": 0,
          "run_ms_p50": 0, "queue_ms_p50": 0, "queue_ms_p95": 0, "rtf_p50": 0.0,
          "jobs": 0, "dropped_partials": 0, "dropped_alternatives": 0, "filtered": 0,
          "by_label": {"final": 0, "alt": 0, "partial": 0, "voice": 0}},
  "gpu": {"util": 35, "mem_used_mb": 9000, "mem_total_mb": 24576, "temp_c": 61, "power_w": 180},
  "latency": {"speech_end_to_raw_ms_p50": 0, "speech_end_to_raw_ms_p95": 0,
              "raw_to_curated_ms_p50": 0, "raw_to_curated_ms_p95": 0},
  "curation": {"mode": "batch", "tier": "fast", "model": "...", "pending": 0, "in_flight": false,
               "batches": 0, "items": 0, "failures": 0, "input_tokens": 0, "output_tokens": 0,
               "cost_usd": 0.0, "cost_usd_per_hour": 0.0, "paused_budget": false,
               "latency_ms_p50": 0, "speaker_changes": 0, "discarded": 0, "last_error": null},
  "counters": {"utterances": 0, "overlaps": 0, "anonymous": 0, "by_attribution": {}},
  "calibration": {"active": false, "step": null, "speech_s": 0, "target_s": 12, "results": []}
}
```

## 10. Worker HTTP / control additions

- Hello: `tuning: dict = {}` (validated with `TableTuning`, unknown keys ignored). The first hello
  of a session decides the pipeline (`tuning.pipeline_mode`): "table" creates/joins the session's
  `TableSession`, "legacy" keeps the existing per-phone pipeline untouched.
- `POST /internal/control` new actions:
  - `"tuning"`: `{session_id, tuning}` -> `TableSession.update_tuning` + scheduler reconfigure
    when model/compute/concurrency changed; if `reconnect`: close that session's audio sockets
    with code 1012 (the VM reconnects them with the new hello). Returns `{applied, reconnect}`.
  - `"calibration"`: `{session_id, calibration: op}` -> section 8 result.
- `POST /internal/table/status` `{session_id, trace?: bool}` -> status (and trace when asked);
  404 when the session has no table pipeline.
- `POST /internal/transcribe` `{session_id?, pcm: base64 PCM16 16 kHz mono (0.3-30 s)}` ->
  `{text, model_id, queue_ms, run_ms, audio_s}`; priority 0; prompt = campaign prompt of the
  session table if any.
- local-host bridge: allow operations `table_status`, `transcribe` (session must match).

## 11. API additions (`apps/api/dungeonbot/table.py`)

- `GET  /api/v1/table/tuning/schema` -> `tuning_schema()`.
- `GET  /api/v1/sessions/{id}/table/tuning` (GM) -> `{tuning, defaults_changed: [keys]}`.
- `PUT  /api/v1/sessions/{id}/table/tuning` (GM) body `{patch: {}, preset: null}` -> validate,
  persist `settings_json["table_tuning"]` (allowed in every session status), push to the worker
  when compute is connected, ledger event `table.tuning` `{tuning, client: {client fields}}`
  -> response `{tuning, reconnect, worker: "applied" | "offline" | "error"}`.
- `GET  /api/v1/sessions/{id}/table/status` (GM) -> worker status (503 when compute offline).
- `GET  /api/v1/sessions/{id}/table/trace` (GM) -> JSON download.
- `GET  /api/v1/sessions/{id}/table/calibration` (participant) -> calibration state.
- `POST /api/v1/sessions/{id}/table/calibration` (GM) `{op: "start"|"next"|"retry"|"skip"|"cancel"|"finish"}`
  -> plan = current participants (players first, GM last) × styles (`cal_styles`; GM gets
  "player" + "npc", players with a character get "player" + "character"); sends worker ops;
  ledger event `table.calibration` `{active, index, steps: [{person_id, name, style, status,
  result}], seconds, prompt}` so every phone shows the instruction.
- `POST /api/v1/sessions/{id}/knowledge/voice-question?model=fast|smart&private=false`
  (participant) body `application/octet-stream` PCM16 16 kHz mono, max `rag_voice_max_s`
  -> worker transcribe -> existing question submission -> `{question, jobs}`.
- Worker hello (`realtime.worker_hello`) includes `tuning`.

## 12. Web console (GM) and phones

- Console (GM only, session page): presets; groups in the schema order with sliders / toggles /
  selects, unit, help, live vs "reconnexion" badge; live fields auto-apply (debounced), others
  need "Appliquer (reconnecte les micros)"; reset per field / group; diff vs defaults.
- Live dashboard (poll status 1 Hz while open): latency KPIs, ASR queue / backlog / RTF, GPU
  util / temperature / VRAM, curation cost per hour, per-phone level vs noise meters with lag,
  presence heatmap (people × phones dB), who-is-speaking bars, open tracks, counters; trace
  download.
- Calibration wizard: GM side (plan, current step, live speech seconds, next / retry / skip /
  finish, auto-advance at target); player side: banner on the targeted phone ("À toi, Robin —
  voix de ton personnage, lis ce texte…"), others "Silence : Robin se présente".
- Push-to-talk rules button on every phone (hold to record, release to send), fast/smart toggle;
  shows the transcribed question and the answer status.
- Capture constraints (echo cancellation, noise suppression, auto gain) from the session tuning
  client fields; `table.tuning` events prompt a microphone restart.
- Transcript: raw text immediately, replaced by the curated text; alternatives and speaker
  candidates in a details popover; curated "discard" lines dimmed and collapsible.

## 13. Validation plan (not run yet — the workstation must stay quiet)

1. Unit tests: presence fit on synthetic gain matrices (1 and 2 simultaneous speakers, lagging
   phone, people without phone), segmenter (overlap continuity, split + word dedupe), scheduler
   (priorities, shedding, reconfigure), curation (batching policy, validation, budget) with a fake
   client, API routes, worker control.
2. `scripts/replay_table.py` on `~/dbeval/table` (simulated phones) with `--asr mock` (CPU) then
   real Whisper: duplicates, coverage, WER, attribution, latency, GPU load for 4 and 7 phones.
3. Friday: live tuning from the console, order: capture -> transcription quality / lag ->
   presence / attribution -> curation -> RAG.


## 14. Durable session archive (added 2026-11-03)

`services/gpu-worker/dungeonbot_worker/table/archive.py` — on the compute PC only, enabled when the worker has
`TABLE_ARCHIVE_DIR` (the local host sets `~/dungeonbot-archive`, `DUNGEONBOT_ARCHIVE=off` disables it) AND the
lobby tuning `archive_enabled` (default on). Every participant sees a red "Partie enregistrée" notice in the
session page while it is on (client field, from `settings.table_tuning_client`).

One directory per table session `<root>/<UTC start>_<session_id>/`:
- `audio/<stream>.wav` (16 kHz PCM16 as received, `archive_audio`, ~115 MB per phone-hour) +
  `audio/<stream>.idx.jsonl` anchors (file sample <-> phone sample_index / session_ms) after every discontinuity;
- `events.jsonl`: every emitted event with full metadata (raw text, phone alternatives, speaker candidates,
  curation result, timing), partials included;
- `decisions.jsonl` (`archive_decisions`): identity decision per utterance (phone levels, frame posterior,
  utterance profile posterior, voiceprint cosines, final choice and source), calibration results, tuning
  changes, presence snapshot every 10 s (matrix, phone gains, phone levels);
- `meta.json` (phones/owners, roster, tuning, counters, durations), `transcript.json` on close (one row per
  utterance: raw text, curated text, speaker before/after curation, category, confidences).

Erase: session erase deletes the directory; a stream / person erase deletes the archive of every table that
contains that phone / person (audio and texts mix everybody), running or closed (`erase_archives` reads each
`meta.json`). No embeddings are ever written. A `detach` (the PC lost the site) purges the transient state but
keeps the archive: the reconnection opens a new directory, so one evening can span several.

A microphone opened from a desktop browser is a table microphone: in a seated lobby its stream has no owner, so
it feeds the presence model and the ASR choice without pulling the voices towards whoever runs that PC.
Status: `status()["archive"]` (dir, phones, records, errors, audio seconds).
