# multimodal-demo

Chat-style web UI for demoing multimodal image support in `applied-science-api`.
Drop an image, pick a transport, ask a question — watch Azure Vision respond.

Supports three transports side-by-side:

| Transport | How it works |
|---|---|
| **REST** | `POST /template-based-generator` — response buffered, revealed word-by-word |
| **gRPC Unary** | `grpcurl … /execute` — single gRPC round-trip, same word-by-word reveal |
| **gRPC Stream** | `grpcurl … /executeStream` — tokens arrive **live from Azure**, stream into the UI in real time |

---

## Prerequisites

| Requirement | Install |
|---|---|
| Python 3.9+ | already on macOS |
| Java 21 | `brew install openjdk@21` |
| Maven | `brew install maven` |
| `grpcurl` | `brew install grpcurl` |
| Docker (running) | needed for Redpanda, which the readiness check depends on |
| `applied-science-api` checked out | see below |

---

## 1 — Start applied-science-api locally

The demo proxies to `applied-science-api` on `localhost:8080`. That repo ships an
`e2e-image-verify` skill whose scripts handle startup — use them rather than
hand-rolling the `mvn quarkus:dev` invocation.

One-time setup, if you don't already have the repo:

```bash
git clone https://github.com/Talkdesk/applied-science-api.git ~/repos/applied-science-api
cd ~/repos/applied-science-api
git submodule update --init

cp .claude/skills/e2e-image-verify/.env.example .env
# Fill in:
#   QUARKUS_S3_AWS_CREDENTIALS_STATIC_PROVIDER_ACCESS_KEY_ID
#   QUARKUS_S3_AWS_CREDENTIALS_STATIC_PROVIDER_SECRET_ACCESS_KEY
#   AI_GENERATIVE_MODELS_REGIONS_DEVREGION_API_KEY
```

Seed the vision template into S3 (one-time — it persists in the bucket).
`seed-s3.sh` reads the IAM keys straight out of `.env`, so no `aws sso login` is needed:

```bash
bash .claude/skills/e2e-image-verify/seed-s3.sh
```

Then start the service:

```bash
cd ~/repos/applied-science-api
.claude/skills/e2e-image-verify/preflight.sh   # optional — verifies Java 21, tooling, .env keys
.claude/skills/e2e-image-verify/start.sh
```

`start.sh` brings up Redpanda via docker compose, launches Quarkus dev mode in the
background, and polls `/q/health/ready` until the service answers (90s timeout).
It prints `✅ Service ready on :8080` and exits — logs go to `/tmp/asapi-e2e.log`,
PID to `/tmp/asapi-e2e.pid`.

| Script | Purpose |
|---|---|
| `preflight.sh` | Checks Java 21, `mvn`, `grpcurl`, `k6`, `aws`, Pillow, and required `.env` keys |
| `seed-s3.sh` | Uploads `vision-e2e-local.yaml` + staging templates to the templates bucket |
| `start.sh` | Starts Redpanda + Quarkus dev mode, waits for readiness |
| `stop.sh` | Kills the dev-mode process |

> `preflight.sh` also requires `k6` and Pillow. Those are only used by the skill's
> load test and image generator — the demo runs fine without them.

### Known issue: `start.sh` times out waiting for :8080

If you see `⚠️ Redpanda not started (docker compose failed)` followed by
`❌ Timed out waiting for :8080`, the cause is the compose file, not the service.
`docker-compose.yml` defines `sonarqube_prompt_tuning_service` with `image: ${MAVEN}` —
a CI-only variable. Locally it renders blank, Compose rejects the entire project
before starting anything, and Redpanda never comes up. Quarkus itself starts fine,
but `/q/health/ready` stays DOWN because the Kafka emitters can't reach `localhost:9092`.

Start Redpanda yourself with any placeholder value for `MAVEN`, then re-run `start.sh`:

```bash
cd ~/repos/applied-science-api
MAVEN=maven:3.9-eclipse-temurin-21 docker compose up -d redpanda
```

Readiness flips to UP within a few seconds — an already-running Quarkus process
reconnects on its own, no restart needed.

To tail the backend or stop it:

```bash
tail -f /tmp/asapi-e2e.log
~/repos/applied-science-api/.claude/skills/e2e-image-verify/stop.sh
```

---

## 2 — Start the demo app

In a new terminal:

```bash
git clone https://github.com/shahkevin-talkdesk/multimodal-demo.git
cd multimodal-demo

python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env   # defaults are fine — service is on localhost:8080

python app.py
```

Open **http://localhost:3000** in your browser.

Once set up, subsequent runs are just:

```bash
# terminal 1
~/repos/applied-science-api/.claude/skills/e2e-image-verify/start.sh

# terminal 2
cd ~/repos/multimodal-demo && source .venv/bin/activate && python app.py
```

---

## Image formats

Azure vision decodes **PNG, JPEG, GIF and WEBP** only. Anything else is transcoded
to JPEG before upload — the UI shows `🔄 converted AVIF → JPEG` when it happens.

| Format | Behavior |
|---|---|
| PNG, JPEG, GIF, WEBP | Passed through untouched |
| AVIF, HEIC/HEIF, TIFF, BMP | Auto-converted to JPEG |
| Anything Pillow can't decode | Clear error naming the actual format |

This matters more than it sounds. Formats are detected by **magic bytes, not file
extension** — news and stock-photo CDNs routinely serve AVIF from `.jpg` URLs, and
iPhone photos are HEIC. Without sniffing, those upload cleanly and then fail deep in
the backend with an opaque `4021200: Model Provider Bad Request`.

Transparency (RGBA/LA/P) is flattened onto white, since JPEG has no alpha channel.

### Azure content filter

Separately from format handling, Azure applies a content filter to the **generated
response**. When it trips, the API returns success with empty content and
`finish_reason: content_filter` — the demo surfaces this rather than rendering
nothing. Photos of people, especially groups of children, are a frequent false
positive on the `sexual` category. The input usually passes; it's the description
that gets suppressed on the way out.

Note this filter is enforced by the Azure deployment and is unaffected by
`has-guardrails=false`, which only disables Talkdesk's own guardrail layer.
On the streaming transport the same block surfaces as
`Aborted / 4021201: blocked by guardrails: [TOXICITY]` instead.

Conversion needs `pillow>=11.3.0` (built-in AVIF) and `pillow-heif` (HEIC), both in
`requirements.txt`. Without them the demo still runs — it just reports unsupported
formats instead of converting them.

---

## 3 — Using the demo

1. **Attach an image** — drag & drop onto the chat window, or click the 📎 button. Up to 10 images per message. Non-JPEG/PNG formats are converted automatically (see [Image formats](#image-formats)).
2. **Choose a transport** — use the selector above the input:
   - `REST` — standard HTTP call
   - `gRPC Unary` — single gRPC round-trip
   - `gRPC Stream` — live token streaming (green pulsing dot = tokens arriving from Azure in real time)
3. **Type a question** (or pick a suggestion chip) and press Enter or ➤.

The AI response appears with a transport badge and timing metadata.

---

## What happens under the hood

```
Browser → Flask (port 3000)
              ↓  POST /attachments/upload-session  (get presigned S3 PUT URL)
              ↓  PUT image bytes → S3
              ↓  POST /template-based-generator    (REST)
                 grpcurl /execute                  (gRPC Unary)
                 grpcurl /executeStream            (gRPC Stream)
              ↑  SSE stream back to browser (tokens arrive as they're generated)
```

For gRPC Stream, tokens from Azure flow through `executeStream` → grpcurl → Flask SSE → browser with no buffering. Every chunk from Azure surfaces immediately in the UI.

---

## Configuration

All configuration lives in `.env`. The defaults work if `applied-science-api` is on `localhost:8080`.

| Key | Default | Description |
|---|---|---|
| `ASAPI_BASE_URL` | `http://localhost:8080` | Base URL of the running service |
| `GRPC_HOST` | `localhost` | gRPC host |
| `GRPC_PORT` | `8080` | gRPC port (unified server, same as REST) |
| `TEMPLATE_NAME` | `vision-e2e-local` | Vision template name (must exist in S3 — see `seed-s3.sh`) |
| `PORT` | `3000` | Port this demo app listens on |

`GRPC_HOST` and `GRPC_PORT` aren't in `.env.example` — the built-in defaults
(`localhost:8080`) are correct for a local backend. Add them to `.env` only if you're
pointing at a different host.
