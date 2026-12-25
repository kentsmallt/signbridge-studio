# SignBridge Studio

**Bidirectional ASL Subtitles (SRT/WebVTT), Deaf-in-the-Loop Caption QA, and Accessible Meeting Hub — Built for [The IRIS 5 Hackathon](https://www.sign-speak.com/hackathon) (Sign-Speak API v1).**

- **Source code (MIT):** https://github.com/kentsmallt/signbridge-studio
- **Live demo (GitHub Pages):** https://kentsmallt.github.io/signbridge-studio/

## Why SignBridge Studio?

Millions of Deaf and hard-of-hearing signers participate in workplace standups, clinic visits, and university seminars where meeting tools only expect speech or typing. **SignBridge Studio** turns Sign-Speak's **IRIS 5** recognition models and signing avatar API into a complete, zero-friction accessibility workstation:

1. **ASL Video / Live Camera → WCAG-Audited Subtitles (SRT / WebVTT / JSON / Markdown)**:
   - Supports all four IRIS 5 models (`iris.5.glimpse`, `iris.5.glance`, `iris.5.view`, `iris.5.gaze`) with domain `hint` context.
   - Automatically audits captions against **WCAG / DCMP readability standards** (≤20 characters/sec reading speed, ≤42 chars/line balanced wrapping, flash-caption check, overlap detection, and request-level confidence review flags).
2. **Deaf-in-the-Loop Correction (`POST /v1/feedback`)**:
   - Signers can edit any domain term inline, immediately regenerate clean `.srt` / `.vtt` files, and submit structured `good`/`bad` ratings + corrections back to Sign-Speak via `POST /v1/feedback`.
3. **Bidirectional Accessible Meeting Hub**:
   - Hearing participants type responses that render as 720p signing avatar videos via `POST /v1/sign/generations` (choosing avatar and original/solid/transparent background).
   - ASL translations can be voiced for hearing teammates via synchronous `POST /v1/audio/speech`.
   - Deterministic meeting extractor merges ASL and hearing turns into chronological **Decisions**, **Action Items**, and **Open Questions** at $0 extra LLM cost.
4. **Live Camera & Real-Time WebRTC Ready**:
   - Mints single-use `s8k_cs_...` client secrets via `POST /v1/realtime/client_secrets` pairing `iris.5.glimpse` (0.86s interim) with `iris.5.glance` (1.91s final) and optional `Sign-Speak-Beta: sign-activity-detection`.

## Architecture

```mermaid
flowchart LR
    U[ASL Signer / Hearing Teammate] --> UI[Zero-CDN WCAG-AA Web UI<br/>docs/index.html]
    UI -->|Local Server /api/* or BYOK s8k_pk_| SRV[Python Stdlib Server<br/>src/signbridge/server.py]
    SRV --> CLI[SignSpeakClient v1<br/>src/signbridge/client.py]
    CLI -->|POST /v1/files<br/>purpose before file| API[(Sign-Speak REST API v1<br/>api.sign-speak.com/v1)]
    CLI -->|POST /v1/sign/translations<br/>iris.5.glance / view / gaze| API
    CLI -->|POST /v1/sign/generations<br/>720p Signing Avatar| API
    CLI -->|POST /v1/audio/speech<br/>Synchronous TTS| API
    CLI -->|POST /v1/feedback<br/>Segment Corrections| API
    CLI -->|POST /v1/realtime/client_secrets<br/>WebRTC s8k_cs_| API
    SRV --> SUB[Subtitle Exporter & WCAG Auditor<br/>SRT / VTT / JSON / MD]
    SRV --> MTG[Bidirectional Meeting Hub<br/>Decisions / Actions / Questions]
```

## Official Sign-Speak API v1 Integration Map

| Feature | Sign-Speak Endpoint | Auth & Headers | Notes |
| --- | --- | --- | --- |
| Media Upload | `POST /v1/files`, `GET /v1/files/{file_id}` | `Authorization: Bearer s8k_sk_...` | Enforces `purpose=input` strictly before `file` part |
| ASL → Text & Segments | `POST /v1/sign/translations`, `GET /v1/sign/translations/{id}` | `Idempotency-Key: <uuid>` | Supports `file_id`, `https://` `url`, inline base64, `hint`, `iris.5.*` |
| Text → ASL Avatar (720p) | `POST /v1/sign/generations`, `GET /v1/sign/generations/{id}` | `Idempotency-Key: <uuid>` | Supports `text`, timed `segments`, `background` (`original`/`solid`/`transparent`) |
| ASL Transcript → Speech | `POST /v1/audio/speech` | `Authorization: Bearer ...` | Synchronous TTS (`default-female` / `default-male`) |
| Signer Feedback Loop | `POST /v1/feedback` | `Idempotency-Key: <uuid>` | Sends `segment_id`, `rating`, `correction`, `comment` |
| Live Camera WebRTC | `POST /v1/realtime/client_secrets` | Optional `Sign-Speak-Beta: sign-activity-detection` | Mints `s8k_cs_...` for `iris.5.glimpse` interim + `iris.5.glance` final |
| Quota & Catalog | `GET /v1/models`, `GET /v1/avatars`, `GET /v1/usage` | `Authorization: Bearer ...` | Tracks rolling 30d `input_seconds` and $100 hackathon credit |

## Judging Criteria Alignment

| Criterion | Weight | How SignBridge Studio Delivers |
| --- | --- | --- |
| Meaningful impact on the Deaf community | 30% | Solves real workplace, clinic, and classroom exclusion with bidirectional ASL ↔ English workflows + Deaf-in-the-loop correction |
| Technical implementation | 25% | Zero-dependency Python v1 client matching OpenAPI 3.2.0, retry/backoff on 429/5xx, strict multipart ordering, 61/61 `pytest -W error` PASS |
| Innovation and creativity | 20% | Combines IRIS 5 captions + WCAG/DCMP readability auditor + inline `POST /v1/feedback` correction loop + deterministic meeting takeaways |
| Accessibility and user experience | 15% | Zero-CDN WCAG-AA UI, High-Contrast mode, A-/A/A+ font scaling, Reduced Motion toggle, full keyboard navigation, 0px mobile/desktop overflow |
| Demonstration and presentation | 10% | Interactive static demo + local server + crisp <3-minute walkthrough script |

## Quickstart ($0 Cost)

### 1. Offline `DEMO_REPLAY` Mode (No API key needed)
```bash
PYTHONPATH=src python3 -m signbridge.server --host 127.0.0.1 --port 8765
# Open http://127.0.0.1:8765
```
Every offline response is explicitly badged `DEMO_REPLAY — Plug in SIGN_SPEAK_API_KEY for live Sign-Speak API`.

### 2. Live Sign-Speak IRIS 5 Mode (Free $100 Hackathon Credit)
```bash
export SIGN_SPEAK_API_KEY="s8k_sk_..."
PYTHONPATH=src python3 -m signbridge.server --host 127.0.0.1 --port 8765
```
Or open the [GitHub Pages demo](https://kentsmallt.github.io/signbridge-studio/) (`docs/index.html`) directly and enter a browser-safe **Publishable Key** (`s8k_pk_...`) in Tab 3.

### 3. Run Automated Tests & HTML QA Gate
```bash
pytest -v -W error
```

## License
MIT License — see [LICENSE](./LICENSE).

## Round 6 — Real-API Hardening & One-Command 1080p Demo

### Edge-case hardening
| Area | Behaviour |
| --- | --- |
| Timeouts / network errors | Per-request socket timeout (`timeout`, default 30 s); retries only for retry-safe requests (GET/HEAD or `Idempotency-Key`), bounded exponential backoff with symmetric jitter (`backoff_base`, `backoff_max`, `jitter`); after exhaustion raises structured `timeout` (HTTP 504) / `network_error` (HTTP 503) with `attempts` and an `action` hint. Never hangs indefinitely. |
| HTTP 429 | Honors `Retry-After` (delta-seconds **or** HTTP-date), falls back to `x-ratelimit-reset-requests` (e.g. `12s`); waits are capped by `max_retry_after` (default 30 s) — above the cap it fails fast with `retry_after_sec`. `quota_exceeded` is never retried (per Sign-Speak docs). |
| Large uploads | Official limits: `POST /v1/files` 10 GB, inline `data` 100 MB, URL 2 GB. `upload_file_path()` streams from disk in 1 MiB chunks (`ChunkedMultipartBody`, replayable for retries) with **`purpose` strictly before `file`**; size is validated before any network I/O (413 `payload_too_large`). Local server: `POST /api/upload?filename=...` streams raw bodies to a temp file (limit `SIGNBRIDGE_MAX_UPLOAD_BYTES`, default 512 MiB) and returns friendly 413 JSON; oversized JSON bodies → 413. The UI checks file size before upload. |
| Empty signing / zero captions | Segments are normalized defensively (drops empty-text rows, repairs NaN/negative/reversed times, fills ids). Empty results yield valid empty SRT, `WEBVTT` header, Markdown note and zeroed summary; UI shows an empty-state note, `N/A` confidence and score 0 (never `undefined`/`NaN`). Demo scenario `empty_signing` exercises this. |
| BYOK keys | `classify_api_key()` distinguishes `s8k_sk_` / `s8k_pk_` / `s8k_admin_` / `s8k_cs_` / invalid / missing without returning key text; malformed configured keys fail fast before any network call; 401/403 carry actionable `action` text; all error messages and server JSON are passed through `redact_secrets()`. UI: invalid / secret / admin / client-secret keys show a red `role=alert` banner, the input is cleared, DOM never contains the key, and **Fall Back to DEMO_REPLAY Now** restores offline mode instantly. Live 401/403 from BYOK calls raise the same banner. |

### Verification commands
```bash
pytest -v -W error                                   # 62 passed incl. headless-Chrome E2E
python3 scripts/e2e_headless.py --report artifacts/e2e_report.json   # CDP E2E, 43 checks
python3 /workspace/money-swarm/qa-redteam/qa_html_gate.py docs/index.html
```

### One-command 1080p demo recording
```bash
# DEMO_REPLAY (offline, $0) — default when SIGN_SPEAK_API_KEY is unset
python3 scripts/record_demo.py --mode demo

# LIVE (after the free $100 key arrives) — server runs with the real key, Tab 1 translates the given HTTPS clip
export SIGN_SPEAK_API_KEY="s8k_sk_..."
python3 scripts/record_demo.py --mode live --video-url "https://YOUR-HOST/asl-clip.mp4"  # replace with your own HTTPS ASL clip
```
Outputs: `artifacts/signbridge-demo-1080p.mp4` (1920x1080, H.264 High, yuv420p, 30 fps, burned-in captions + soft `mov_text` subtitle track), `artifacts/signbridge-demo-1080p.srt`, `artifacts/signbridge-demo-1080p-report.json` (ffprobe + browser error summary). `--mode live` refuses to run (exit 2) if the key is missing or malformed. The recording drives headless Chrome at 1920x1080 through title card → Tab 1 translation + WCAG audit → clinic low-confidence + inline Deaf-in-the-loop correction → Tab 2 avatar reply + meeting summary → Tab 3 WebRTC payload + BYOK error banner → accessibility toggles → end card with live pytest / QA-gate results. Runtime ≈ 3.5 minutes end to end.
