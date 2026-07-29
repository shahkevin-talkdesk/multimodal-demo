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


# ── Image format sniffing & transcoding ───────────────────────────────────────
# Azure vision accepts PNG, JPEG, GIF and WEBP only. Browsers set Content-Type
# from the file extension, so an AVIF/HEIC saved as .jpg (common on news-site
# CDNs and straight off an iPhone) sails through the upload and dies at the
# model provider with an opaque "4021200: Model Provider Bad Request".
# Sniff the real bytes up front, and transcode what Pillow can decode.

SUPPORTED = {"png": "image/png", "jpeg": "image/jpeg",
             "gif": "image/gif", "webp": "image/webp"}

# Anything not in SUPPORTED (AVIF, HEIC, TIFF, BMP, …) is transcoded to JPEG.

import io

try:
    from PIL import Image
    try:                      # HEIC/HEIF needs the pillow-heif plugin
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    PIL_AVAILABLE = True
except ImportError:           # demo still runs without Pillow, just can't convert
    PIL_AVAILABLE = False


def transcode_to_jpeg(raw):
    """Decode any Pillow-readable image and re-encode as JPEG. Returns bytes."""
    img = Image.open(io.BytesIO(raw))
    img.load()
    if img.mode in ("RGBA", "LA", "P", "PA"):
        # Flatten transparency onto white — JPEG has no alpha channel
        img = img.convert("RGBA")
        flat = Image.new("RGB", img.size, (255, 255, 255))
        flat.paste(img, mask=img.split()[-1])
        img = flat
    elif img.mode != "RGB":
        img = img.convert("RGB")
    out = io.BytesIO()
    img.save(out, "JPEG", quality=90, optimize=True)
    return out.getvalue()


def sniff_format(raw):
    """Identify image format from magic bytes. Returns a short name or None."""
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if raw[:2] == b"\xff\xd8":
        return "jpeg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    if raw[4:8] == b"ftyp":
        brand = raw[8:12]
        if brand in (b"avif", b"avis"):
            return "avif"
        if brand in (b"heic", b"heix", b"hevc", b"mif1", b"msf1"):
            return "heic"
        return "iso-media"
    if raw[:4] == b"II*\x00" or raw[:4] == b"MM\x00*":
        return "tiff"
    if raw[:2] == b"BM":
        return "bmp"
    return None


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

def _blocked_reason(choice):
    """Return a human-readable notice if Azure's content filter suppressed the answer."""
    if (choice.get("finish_reason") or "") != "content_filter":
        return None
    tripped = [cat for cat, res in (choice.get("content_filter_results") or {}).items()
               if isinstance(res, dict) and res.get("filtered")]
    cats = ", ".join(tripped) if tripped else "unspecified"
    return (f"⚠️ Azure's content filter blocked the response (category: {cats}). "
            f"The model did read the image and generate an answer — Azure suppressed it "
            f"on the way out. This is a known false positive for photos of people, "
            f"especially children. The prompt itself passed all filters.")


def _answer_from_payload(payload):
    """(answer, usage) — falls back to a filter notice when content is empty."""
    choices = payload.get("choices", [])
    choice = choices[0] if choices else {}
    answer = ((choice.get("message") or {}).get("content") or "").strip()
    if not answer:
        answer = _blocked_reason(choice) or (
            "⚠️ The model returned an empty response "
            f"(finish_reason: {choice.get('finish_reason') or 'unknown'}).")
    return answer, payload.get("usage", {})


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
    return _answer_from_payload(payload)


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
    return _answer_from_payload(payload)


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
    emitted = False
    last_choice = {}
    for line in proc.stdout:
        buf += line
        buf = buf.lstrip()
        while buf:
            try:
                obj, end = decoder.raw_decode(buf)
                buf = buf[end:].lstrip()
                p = obj.get("payload") or obj
                for ch in p.get("choices", []):
                    if ch.get("finish_reason"):
                        last_choice = ch
                    delta = ((ch.get("delta") or {}).get("content") or "")
                    if delta:
                        emitted = True
                        yield delta
            except json.JSONDecodeError:
                break
    if not emitted:
        yield _blocked_reason(last_choice) or (
            "⚠️ The stream completed without returning any tokens "
            f"(finish_reason: {last_choice.get('finish_reason') or 'unknown'}).")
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

            # Normalize anything Azure can't decode before spending an S3 round-trip
            normalized = []
            for raw, filename, _ in images_data:
                fmt = sniff_format(raw)

                if fmt in SUPPORTED:
                    # Trust sniffed bytes over the browser's extension-derived guess
                    normalized.append((raw, filename, SUPPORTED[fmt]))
                    continue

                if not PIL_AVAILABLE:
                    yield sse({"type": "error", "message":
                        f"'{filename}' is {(fmt or 'an unrecognized format').upper()}, which Azure "
                        f"vision can't read, and Pillow isn't installed to convert it. "
                        f"Run: pip install -r requirements.txt"})
                    return

                try:
                    converted = transcode_to_jpeg(raw)
                except Exception as exc:
                    yield sse({"type": "error", "message":
                        f"'{filename}' is {(fmt or 'an unrecognized format').upper()}, which Azure "
                        f"vision can't read (it accepts PNG, JPEG, GIF, WEBP), and converting it "
                        f"failed: {exc}"})
                    return

                yield sse({"type": "converted", "filename": filename,
                           "from": fmt or "unknown", "to": "jpeg",
                           "before_bytes": len(raw), "after_bytes": len(converted)})
                normalized.append((converted, filename, "image/jpeg"))

            attachment_ids = []
            for i, (raw, filename, mime_type) in enumerate(normalized):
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
