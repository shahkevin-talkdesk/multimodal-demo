# multimodal-demo

Chat-style web UI for demoing the multimodal image support feature in `applied-science-api`.
Drop an image, type a question, watch Azure Vision respond in real time.

## Prerequisites

- `applied-science-api` running locally on `:8080` (`mvn quarkus:dev` with real S3 + Azure creds)
- Python 3.9+

## Setup

```bash
cd ~/repos/multimodal-demo
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # defaults are fine if service is on :8080
```

## Run

```bash
source .venv/bin/activate
python app.py
# Open http://localhost:3000
```

## Usage

1. Drag & drop an image onto the chat window (or click 📎)
2. Type a question — or click one of the suggestion chips
3. Hit Enter or ➤ — watch the upload → store → analyze steps animate
4. The AI response streams in character-by-character

Supports up to 10 images in a single message.

## What happens under the hood

```
Browser → Flask (port 3000) → applied-science-api (port 8080)

1. POST /attachments/upload-session   → attachment_id + presigned PUT URL
2. PUT  <presigned_put_url>           → image bytes land in S3
3. POST /template-based-generator    → Azure Vision fetches presigned GET URL → response
```

The demo app is a thin Flask proxy — it holds no images, all storage is in S3.
