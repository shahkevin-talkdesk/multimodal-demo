import os
import time
import uuid
import json
import subprocess
import requests
from flask import Flask, request, render_template, Response
from dotenv import load_dotenv

load_dotenv()

ASAPI_BASE    = os.getenv("ASAPI_BASE_URL", "http://localhost:8080")
GRPC_HOST     = os.getenv("GRPC_HOST", "localhost")
GRPC_PORT     = os.getenv("GRPC_PORT", "8080")
TEMPLATE_NAME = os.getenv("TEMPLATE_NAME", "vision-e2e-local")
PRODUCT       = os.getenv("X_REQUEST_PRODUCT", "AGENT_ASSIST")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024


# ── SSE helper ────────────────────────────────────────────────────────────────

def sse(data):
    return f"data: {json.dumps(data)}\n\n"


# ── gRPC payload ─────────────────────────────────────────────────────────────

def _grpc_payload(attachment_ids, question, interaction_id):
    parts = [{"text": {"text": question}}]
    for att_id in attachment_ids:
        parts.append({"image": {"attachmentId": att_id, "detail": "auto"}})
    return json.dumps({
        "name": TEMPLATE_NAME,
        "version": "1",
        "headers": {"product": PRODUCT, "interactionId": interaction_id},
        "messages": [{"role": "user", "parts": parts}],
    })


# ── Transport implementations ─────────────────────────────────────────────────

def call_rest(attachment_ids, question, interaction_id):
    content = [{"type": "text", "text": question}]
    for att_id in attachment_ids:
        content.append({"type": "image_url",
                         "image_url": {"url": f"td-attachment://{att_id}", "detail": "auto"}})
    r = requests.post(
        f"{ASAPI_BASE}/template-based-generator",
        json={"name": TEMPLATE_NAME, "version": "1",
              "messages": [{"role": "USER", "content": content}]},
        headers={"Content-Type": "application/json",
                 "X-Request-Product": PRODUCT,
                 "X-Request-Interaction-ID": interaction_id},
        timeout=60,
    )
    r.raise_for_status()
    payload = r.json().get("payload") or r.json()
    choices = payload.get("choices", [])
    answer = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
    return answer, payload.get("usage", {})


def call_grpc_unary(attachment_ids, question, interaction_id):
    result = subprocess.run(
        ["grpcurl", "-plaintext", "-d",
         _grpc_payload(attachment_ids, question, interaction_id),
         f"{GRPC_HOST}:{GRPC_PORT}", "proto.AiPlatformFunctions/execute"],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "grpcurl exited non-zero")
    payload = json.loads(result.stdout).get("payload") or json.loads(result.stdout)
    choices = payload.get("choices", [])
    answer = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
    return answer, payload.get("usage", {})


def stream_grpc(attachment_ids, question, interaction_id):
    """Generator — yields raw delta strings from executeStream as they arrive."""
    proc = subprocess.Popen(
        ["grpcurl", "-plaintext", "-d",
         _grpc_payload(attachment_ids, question, interaction_id),
         f"{GRPC_HOST}:{GRPC_PORT}", "proto.AiPlatformFunctions/executeStream"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
    )
    decoder = json.JSONDecoder()
    buf = ""
    for line in proc.stdout:
        buf += line
        buf = buf.lstrip()
        while buf:
            try:
                obj, end = decoder.raw_decode(buf)
                buf = buf[end:].lstrip()
                p = obj.get("payload") or obj
                for ch in p.get("choices", []):
                    delta = ((ch.get("delta") or {}).get("content") or "")
                    if delta:
                        yield delta
            except json.JSONDecodeError:
                break
    proc.wait()
    if proc.returncode != 0:
        err = proc.stderr.read()
        if err.strip():
            raise RuntimeError(err.strip())


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/status")
def status():
    try:
        r = requests.get(f"{ASAPI_BASE}/q/health/ready", timeout=2)
        return json.dumps({"ok": r.status_code == 200}), 200, {"Content-Type": "application/json"}
    except Exception:
        return json.dumps({"ok": False}), 200, {"Content-Type": "application/json"}


@app.route("/api/analyze", methods=["POST"])
def analyze():
    # Read all file data before entering the generator (request context closes after return)
    images_data = [
        (img.read(), img.filename or "image.png", img.content_type or "image/png")
        for img in request.files.getlist("images")
    ]
    question  = request.form.get("question", "Describe what you see in this image.")
    transport = request.form.get("transport", "rest")  # rest | grpc | grpc-stream

    def event_stream():
        t0 = time.time()
        interaction_id = str(uuid.uuid4())

        try:
            # ── Upload ───────────────────────────────────────────────────
            yield sse({"type": "step", "step": "uploading", "total": len(images_data)})
            attachment_ids = []
            for i, (raw, filename, mime_type) in enumerate(images_data):
                sess = requests.post(
                    f"{ASAPI_BASE}/attachments/upload-session",
                    json={"filename": filename, "mime_type": mime_type, "size_bytes": len(raw)},
                    headers={"Content-Type": "application/json"}, timeout=10,
                )
                sess.raise_for_status()
                sess_data = sess.json()
                requests.put(
                    sess_data["presigned_put_url"], data=raw,
                    headers={"Content-Type": mime_type, "x-amz-meta-filename": filename},
                    timeout=30,
                )
                attachment_ids.append(sess_data["attachment_id"])
                yield sse({"type": "uploaded", "index": i + 1, "total": len(images_data),
                           "attachment_id": sess_data["attachment_id"]})

            # ── Generate ─────────────────────────────────────────────────
            yield sse({"type": "step", "step": "generating", "transport": transport})

            if transport == "grpc-stream":
                # Real server-side streaming — tokens arrive live from Azure
                for token in stream_grpc(attachment_ids, question, interaction_id):
                    yield sse({"type": "token", "text": token})
                yield sse({"type": "done", "elapsed_ms": int((time.time() - t0) * 1000),
                           "transport": transport})

            else:
                if transport == "grpc":
                    answer, usage = call_grpc_unary(attachment_ids, question, interaction_id)
                else:
                    answer, usage = call_rest(attachment_ids, question, interaction_id)

                # Word-by-word reveal for non-streaming transports
                words = answer.split(" ")
                for i, word in enumerate(words):
                    yield sse({"type": "token",
                               "text": word + (" " if i < len(words) - 1 else "")})
                    time.sleep(0.015)

                yield sse({"type": "done", "elapsed_ms": int((time.time() - t0) * 1000),
                           "usage": usage, "transport": transport})

        except Exception as exc:
            yield sse({"type": "error", "message": str(exc)})

    return Response(
        event_stream(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


if __name__ == "__main__":
    port = int(os.getenv("PORT", 3000))
    print(f"\n  Vision AI Demo  →  http://localhost:{port}\n")
    app.run(port=port, debug=True, threaded=True)
