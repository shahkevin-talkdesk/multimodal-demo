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
| `grpcurl` | `brew install grpcurl` |
| `applied-science-api` running locally | see below |

---

## 1 — Start applied-science-api locally

The demo proxies to `applied-science-api` on `localhost:8080`. You need it running in dev mode with real S3 + Azure credentials.

Clone the repo if you haven't already:

```bash
git clone https://github.com/Talkdesk/applied-science-api.git ~/repos/applied-science-api
cd ~/repos/applied-science-api
git submodule update --init
```

Create `.env` in the repo root (copy from the skill's example and fill in the three secrets):

```bash
cp .claude/skills/e2e-image-verify/.env.example .env
# Fill in:
#   QUARKUS_S3_AWS_CREDENTIALS_STATIC_PROVIDER_ACCESS_KEY_ID
#   QUARKUS_S3_AWS_CREDENTIALS_STATIC_PROVIDER_SECRET_ACCESS_KEY
#   AI_GENERATIVE_MODELS_REGIONS_DEVREGION_API_KEY
```

Start the service:

```bash
cd ~/repos/applied-science-api
source .env

export JAVA_HOME=/opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home

mvn -q clean quarkus:dev -Djgitver.skip=true \
  -Dmultimodal.enabled=true \
  -Dtemporal.enabled=false \
  "-Dquarkus.s3.endpoint-override=" \
  "-Dquarkus.s3.path-style-access=false" \
  "-Dprompt-templates.region=us-east-1" \
  "-Dllm-attachments.bucket-name=${LLM_ATTACHMENTS_BUCKET_NAME}" \
  "-Dprompt-templates.bucket-name=${PROMPT_TEMPLATES_BUCKET_NAME}" \
  "-Dquarkus.s3.aws.region=${QUARKUS_S3_AWS_REGION}" \
  "-Dquarkus.s3.aws.credentials.static-provider.access-key-id=${QUARKUS_S3_AWS_CREDENTIALS_STATIC_PROVIDER_ACCESS_KEY_ID}" \
  "-Dquarkus.s3.aws.credentials.static-provider.secret-access-key=${QUARKUS_S3_AWS_CREDENTIALS_STATIC_PROVIDER_SECRET_ACCESS_KEY}" \
  "-Dai.generative.models.config.gpt41mini.deployment-keys=devvisiongpt41mini" \
  "-Dai.generative.models.deployments.devvisiongpt41mini.region-key=devregion" \
  "-Dai.generative.models.deployments.devvisiongpt41mini.provider=AZURE" \
  "-Dai.generative.models.deployments.devvisiongpt41mini.name=${E2E_AZURE_DEPLOYMENT_ID}" \
  "-Dai.generative.models.deployments.devvisiongpt41mini.has-guardrails=false" \
  "-Dai.generative.models.deployments.devvisiongpt41mini.vision-capable=true" \
  "-Dai.generative.models.regions.devregion.host=${AI_GENERATIVE_MODELS_REGIONS_DEVREGION_HOST}" \
  "-Dai.generative.models.regions.devregion.api-key=${AI_GENERATIVE_MODELS_REGIONS_DEVREGION_API_KEY}"
```

Wait until the console prints `Listening on: http://0.0.0.0:8080`. Confirm it's ready:

```bash
curl http://localhost:8080/q/health/ready
# → {"status":"UP", ...}
```

> **Tip:** you also need the vision template seeded in S3. Run this once:
> ```bash
> aws sso login --profile sandbox
> bash .claude/skills/e2e-image-verify/seed-s3.sh
> ```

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

---

## 3 — Using the demo

1. **Attach an image** — drag & drop onto the chat window, or click the 📎 button. Up to 10 images per message.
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
| `TEMPLATE_NAME` | `vision-e2e-local` | Vision template name (must exist in S3) |
| `PORT` | `3000` | Port this demo app listens on |
