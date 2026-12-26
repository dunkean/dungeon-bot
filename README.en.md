# DungeonBot

**Live transcription for tabletop RPG sessions, using the players' phones as microphones.**

[Version française](README.md)

Players put their phones on the table and open a link. DungeonBot listens to every microphone, picks the best ones, transcribes the French speech and works out who is talking. The session log appears live in the browser. A table assistant called Merlin answers rules questions and rolls dice.

The interface, the prompts and most of the documentation are in French.

![Game master screen with demonstration data](docs/screenshots/02-partie-md-ecran.png)

*Demonstration data, captured in October 2026. The interface has changed since: the table screen now looks like a chat.*

> **This is alpha software.** It is usable but not ready for a public service. Accuracy has not been measured at real tables.

## What it does

- **Many phones, one log.** A sentence heard by four microphones should appear once.
- **Speaker names.** Attribution combines the sound level on each phone with a voiceprint, recorded with the person's consent.
- **One link per table.** Players join without an account, in the browser or with the [Android app](apps/android/README.md), which keeps the microphone open with the screen off.
- **Rules answers with sources.** The D&D 5e SRD 5.1 and 5.2.1 are included and searchable offline.
- **Game master tools.** Private scenario, private messages, character sheets, initiative and session summary.
- **Data control.** Per-person export and erasure, encrypted voice clips, and no session audio kept by default.

## How it works

```text
Phones ──HTTPS/WSS──▶ Site (API + web) ◀──outgoing connection── PC with a GPU
  16 kHz PCM            small VM, no GPU                          speech, voices, LLM
```

The PC transcribes with [faster-whisper](https://github.com/SYSTRAN/faster-whisper). An LLM can then clean up the text. It can run locally, or use Anthropic or OpenAI with your own key, in which case session text is sent to that provider.

## Try the demo without a GPU

You need Python 3.12, [uv](https://docs.astral.sh/uv/), Node 22.21 or later, and Bash (use WSL on Windows).

```bash
git clone https://github.com/dunkean/dungeon-bot.git
cd dungeon-bot
make setup
```

Then run each of these in its own terminal:

```bash
make api
make worker
make web
```

Open **http://localhost:5173**, using that exact name. The demo uses your real microphone, but the sentences it shows are fake and labeled `[DÉMO]`. Real transcription needs an NVIDIA GPU.

For a real session, start with the [host software](docs/LOCAL_HOST.md) and [deployment](DEPLOY.md) guides (in French).

**Ask everyone at the table before recording.** Voiceprints are biometric data, and whoever hosts DungeonBot is responsible for complying with the law.

## License

The code is under [AGPL-3.0](LICENSE). Rules data and models have their own licenses: see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). This is an independent project, not affiliated with Wizards of the Coast.
