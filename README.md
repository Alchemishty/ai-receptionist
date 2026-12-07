# AI Receptionist

An experimental AI receptionist for English, Hindi, and Hinglish calls. Try a typed or browser voice call, see what reaches the owner, and inspect how the receptionist decided to handle it. The app simulates phone calls and includes a demo owner and contact directory.

## Architecture

```mermaid
flowchart LR
    Browser["Browser · Next.js"] -->|REST / SSE| API["Brain API · FastAPI"]
    Browser <-->|WebRTC via LiveKit| Voice["Voice worker · LiveKit Agents"]
    API --> DB[("Supabase Postgres")]
    Voice --> DB
    Jobs["Job worker · post-call processing"] --> DB
    Voice --> VAD["Silero VAD + local turn detector"]
    Voice --> STT["Deepgram Nova-3 · multilingual STT"]
    STT --> Screen["Screener · Claude Haiku 5.5"]
    Screen --> Policy["Deterministic policy"]
    API --> Screen
    Policy --> Reply["Responder · Claude Haiku 4.5"]
    Policy -->|Fixed lines| TTS["Cartesia · TTS"]
    Reply -->|Complete sentences| TTS
    TTS --> Voice
```

- **Framework.** LiveKit Agents handles the realtime voice session, including WebRTC audio, voice activity detection, turn detection, and playback. In the cascade, an LLM extracts caller identity, purpose, and other evidence. Python policy combines it with owner rules and call state to decide whether to ring, take a message, handle the request, or decline. The Responder words that decision. Some decisions use a fixed line.
- **Streaming.** After policy authorizes a reply, the Responder streams text. The worker sends the first complete sentence to Cartesia while the rest of the text is still generating. Screening is a separate dependency: policy waits for the complete structured output and validates it before routing. The current Screener asks for new or corrected facts and carries accepted facts forward within the call.
- **Prewarming.** LiveKit keeps idle worker processes prewarmed with Silero VAD and the local turn detector loaded. A call opens a per-call database pool and loads the owner profile and directory before building caller context. The measured caller-context lookup was about **30 ms median**. That measurement covers the lookup itself.

## Hosting

| Component | Where it runs |
|---|---|
| Voice worker | AWS EC2 in Mumbai (`ap-south-1`) in the measured deployment |
| STT | Deepgram Nova-3. The browser baseline used the default global endpoint. This repo uses the India endpoint for voice and the audio harness. |
| LLMs | Anthropic global API in the measured setup. The Responder also supports an optional Amazon Bedrock route. |
| TTS | Cartesia global endpoint. The browser baseline measured **63 ms median** to first audio byte. |

In a separate paired streaming STT test from the Mumbai worker, Deepgram India saved **192 ms median** from end of audio to final transcript (12 paired runs, 172–242 ms savings).

## Voice latency

### Browser baseline

These measurements came from the earlier browser deployment, before sparse extraction and the switch to Deepgram India.

| Browser audio after caller speech ended | Median | Range |
|---|---:|---:|
| First filler | 1.42 s | 1.38–1.54 s |
| Purpose question after the caller gave their name | 3.05 s | 2.87–3.47 s |
| First delivery-related reply | 4.01 s | 3.76–4.44 s |

| Stage | Median | Range |
|---|---:|---:|
| Estimated speech end → VAD end notification | 256 ms | 256 ms |
| Estimated speech end → final STT transcript | 444 ms | 420–520 ms |
| Estimated speech end → turn committed | 506 ms | 502–544 ms |
| Screener request → complete structured output | 2,106 ms | 1,856–3,160 ms |
| Responder request → first token, when used | 559 ms | 539–569 ms |
| Cartesia request → first audio byte | 63 ms | 57–75 ms |
| TTS request → server playback callback | 65 ms | 59–77 ms |
| Browser elapsed time minus server elapsed time | 476 ms | 387–571 ms |
| Browser ↔ LiveKit round trip | 77 ms | 69–99 ms |

The Screener was the largest measured model stage. Timers with the same starting point and overlapping stages should be read independently.

### Sparse extraction + India endpoint

The newer **local audio replay** covered five current golden cases and three historical cases. Four of eight matched their expected outcomes. The app rejected three sparse updates, and one call closed without saving the requested message.

| Stage | Median | Range |
|---|---:|---:|
| Caller audio end → final STT transcript (9 turns) | 348 ms | 288–396 ms |
| Screener request → accepted structured output (6 turns) | 2,290 ms | 1,527–2,742 ms |
| Screening completed → reply dispatched (9 turns) | 2,267 ms | 1–4,015 ms |
| Caller audio end → first reply detected (7 answered calls, including recovery prompts) | 5.21 s | 4.95–9.21 s |

In a separate successful Swiggy replay, the Gate 2 instructions began at **5.49 s**. Screening finished at **2.71 s**, and the instructions waited **2.51 s** for the disclosure and acknowledgement already playing. The newer build has yet to be measured with the browser timing setup.

### What we tried

- **Sequential screening → policy → speech.** This remains the production shape. It gives policy validated evidence before it authorizes an action or response.
- **Parallel Screener and Responder.** The prototype generated a candidate from the previous directive while screening ran. It kept the text buffered until policy approved the current decision. In the 37-case run, all 58 candidates were discarded because the final directive or transcript contract changed, or because policy chose a fixed line. Model calls increased from 110 to 172.
- **Stateful planner with selective extraction.** A prototype reused call state and tried to skip extraction when the next turn added no material evidence. On eight identical caller tapes, all architectures still made 12 full extractions. The planner added work and missed the correctness bar. The current sparse extractor keeps accepted facts within a call while preserving the sequential policy decision.

## Run locally

Install Python 3.12 or later, [uv](https://docs.astral.sh/uv/), Node.js 22.12 or later, pnpm 10, and Docker Compose. Voice also needs PortAudio (for example, `brew install portaudio` on macOS or `apt-get install libportaudio2` on Debian).

### Database and API

From the repository root:

```sh
docker compose -f db/docker-compose.test.yml up -d
cd agent
uv sync --locked
export DATABASE_URL=postgresql://postgres:postgres@localhost:54329/receptionist_test
export ANTHROPIC_API_KEY=your_key
uv run receptionist-migrate
uv run receptionist-api serve
```

### Web app

From the repository root in another terminal:

```sh
cd web
cp .env.example .env.local
pnpm install --frozen-lockfile
pnpm dev
```

Open http://localhost:3000 and complete onboarding or load the demo owner. The dashboard shows call history and rules. The developer view shows transcripts, extracted evidence, and decisions.

### Browser voice and background jobs

Set `CARTESIA_API_KEY`, `LIVEKIT_URL`, `LIVEKIT_API_KEY`, and `LIVEKIT_API_SECRET` in the API terminal before starting the API for voice calls. In a separate terminal, set those same variables plus `ANTHROPIC_API_KEY`, `DATABASE_URL`, and `DEEPGRAM_API_KEY`, then run:

```sh
cd agent
uv run python ../deploy/download_models.py
uv run receptionist-voice worker --dev
```

The voice worker and audio test harness both use `https://api.in.deepgram.com/v1/listen`. Use headphones when testing voice to reduce echo.

Run `uv run receptionist-worker` from `agent/` in another terminal with `DATABASE_URL` and `ANTHROPIC_API_KEY` set to enable post-call jobs.

### Typed call without the web app

With `ANTHROPIC_API_KEY` set, run the text console from the repository root using the in-memory demo directory:

```sh
cd agent
env -u DATABASE_URL uv run receptionist-text --number +919876543210
```

## Work on the project

- `agent/` contains the core policy, model adapters, API, voice worker, tests, and eval datasets.
- `web/` contains the browser simulator, owner dashboard, and developer trace view.
- `db/` contains migrations, demo data, and a local Postgres Compose file.
- `deploy/` contains the container build helpers and deployment templates.

Run `make check` from the repository root with the local test database started. Run web checks separately with `make web-check`. With model credentials configured, run the evaluation suite using `uv run receptionist-eval run` from `agent/`.
