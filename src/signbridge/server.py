"""Zero-dependency local HTTP server for SignBridge Studio (stdlib ThreadingHTTPServer)."""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import mimetypes
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .client import (
    MAX_FILE_UPLOAD_BYTES,
    SignSpeakAPIError,
    SignSpeakClient,
    classify_api_key,
    redact_secrets,
)
from .meeting import build_meeting_summary, merge_meeting_turns
from .models import DEMO_REPLAY_NOTICE, IRIS_MODELS, TranslationResult, TranslationSegment
from .replay_fixtures import DEMO_SCENARIOS
from .subtitles import (
    audit_subtitles,
    export_json,
    export_markdown_transcript,
    export_srt,
    export_vtt,
)

DEFAULT_DOCS_DIR = Path(__file__).resolve().parents[2] / "docs"
MAX_BODY_BYTES = 12 * 1024 * 1024  # 12 MB safety cap for JSON endpoints
# Raw binary upload endpoint (POST /api/upload): streamed to POST /v1/files in live mode.
MAX_RAW_UPLOAD_BYTES = int(os.environ.get("SIGNBRIDGE_MAX_UPLOAD_BYTES", str(512 * 1024 * 1024)))
UPLOAD_READ_CHUNK = 1024 * 1024
EMPTY_SCENARIO_ID = "empty_signing"


class BodyTooLargeError(ValueError):
    """Raised when a request body exceeds the endpoint's size guardrail."""


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw.isdigit() else default


class SignBridgeServer(ThreadingHTTPServer):
    """ThreadingHTTPServer holding a configured SignSpeakClient and docs directory."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        client: SignSpeakClient | None = None,
        docs_dir: Path | None = None,
    ) -> None:
        self.client = client or SignSpeakClient()
        self.docs_dir = (docs_dir or DEFAULT_DOCS_DIR).resolve()
        self.max_raw_upload_bytes = min(MAX_FILE_UPLOAD_BYTES, _env_int("SIGNBRIDGE_MAX_UPLOAD_BYTES", MAX_RAW_UPLOAD_BYTES))
        super().__init__(server_address, SignBridgeRequestHandler)


class SignBridgeRequestHandler(BaseHTTPRequestHandler):
    server: SignBridgeServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = redact_secrets(json.dumps(payload, ensure_ascii=False)).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(
        self,
        status: int,
        content: bytes,
        content_type: str,
        download_name: str | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.end_headers()
        self.wfile.write(content)

    def _drain_body(self, limit: int = 64 * 1024 * 1024) -> None:
        """Discard an over-limit request body (bounded) so the client can read our 413 reply."""
        try:
            remaining = min(int(self.headers.get("Content-Length", "0") or 0), limit)
        except ValueError:
            remaining = 0
        self.connection.settimeout(10)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(UPLOAD_READ_CHUNK, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass
        self.close_connection = True

    def _read_json_body(self) -> dict[str, Any]:
        length_hdr = self.headers.get("Content-Length", "0")
        try:
            length = int(length_hdr)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length < 0:
            raise ValueError("Invalid Content-Length header")
        if length > MAX_BODY_BYTES:
            self._drain_body()
            raise BodyTooLargeError(
                f"Request body is {length} bytes, above the {MAX_BODY_BYTES // 1024 // 1024} MB JSON limit. "
                "For large videos use the raw upload endpoint POST /api/upload."
            )
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError("Request body must be valid JSON") from exc
        if not isinstance(data, dict):
            raise ValueError("JSON root must be an object")
        return data

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            if path == "/api/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "service": "signbridge-studio",
                        "mode": self.server.client.mode,
                        "is_live": self.server.client.is_live,
                        "notice": None if self.server.client.is_live else DEMO_REPLAY_NOTICE,
                        "api_base_url": self.server.client.base_url,
                        "key": self.server.client.key_info,
                        "limits": {
                            "json_body_bytes": MAX_BODY_BYTES,
                            "raw_upload_bytes": self.server.max_raw_upload_bytes,
                            "sign_speak_files_bytes": MAX_FILE_UPLOAD_BYTES,
                        },
                    },
                )
                return

            if path == "/api/scenarios":
                scenarios = [
                    {
                        "id": s["id"],
                        "title": s["title"],
                        "description": s["description"],
                        "hint": s["hint"],
                        "duration_sec": s["duration_sec"],
                        "confidence": s["confidence"],
                        "segment_count": len(s["segments"]),
                    }
                    for s in DEMO_SCENARIOS.values()
                ]
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "mode": self.server.client.mode,
                        "notice": None if self.server.client.is_live else DEMO_REPLAY_NOTICE,
                        "scenarios": scenarios,
                    },
                )
                return

            if path == "/api/models":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "mode": self.server.client.mode,
                        "models": self.server.client.list_models(),
                        "iris_benchmarks": [m.to_dict() for m in IRIS_MODELS.values()],
                    },
                )
                return

            if path == "/api/avatars":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "mode": self.server.client.mode,
                        "avatars": [a.to_dict() for a in self.server.client.list_avatars()],
                    },
                )
                return

            if path == "/api/usage":
                self._send_json(HTTPStatus.OK, self.server.client.get_usage().to_dict())
                return

            self._serve_static(path)
        except SignSpeakAPIError as exc:
            self._send_api_error(exc)
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": {"message": str(exc)}})

    def _send_api_error(self, exc: SignSpeakAPIError) -> None:
        status = exc.status_code or HTTPStatus.BAD_GATEWAY
        if status < 400 or status > 599:
            status = HTTPStatus.BAD_GATEWAY
        self._send_json(status, {"error": exc.to_dict()})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            if path == "/api/upload":
                self._handle_raw_upload(parsed.query)
                return
            body = self._read_json_body()
            if path == "/api/key/validate":
                self._handle_key_validate(body)
                return
            if path == "/api/translate":
                self._handle_translate(body)
                return
            if path == "/api/generate":
                self._handle_generate(body)
                return
            if path == "/api/speech":
                self._handle_speech(body)
                return
            if path == "/api/feedback":
                self._handle_feedback(body)
                return
            if path == "/api/realtime/session":
                self._handle_realtime(body)
                return
            if path == "/api/export":
                self._handle_export(body)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": {"message": f"Unknown endpoint: {path}"}})
        except BodyTooLargeError as exc:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"error": {"code": "payload_too_large", "status_code": 413, "message": str(exc)}},
            )
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": {"code": "invalid_request", "message": str(exc)}})
        except SignSpeakAPIError as exc:
            self._send_api_error(exc)
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": {"message": str(exc)}})

    def _handle_translate(self, body: dict[str, Any]) -> None:
        model = str(body.get("model", "iris.5.glance"))
        scenario_id = str(body.get("scenario_id", "product_standup"))
        hint = body.get("hint")
        url = body.get("url")
        inline_b64 = body.get("inline_base64")
        mime_type = str(body.get("mime_type", "video/mp4"))
        filename = str(body.get("filename", "clip.mp4"))

        client = self.server.client
        if scenario_id == EMPTY_SCENARIO_ID and not client.is_live:
            result = TranslationResult(
                id="slrtx_demo_empty_signing",
                object="sign.translation",
                model=model if model in IRIS_MODELS else "iris.5.glance",
                status="completed",
                sign_language="ase",
                language="en",
                text="",
                confidence=None,
                segments=[],
                created_at=0,
                mode="DEMO_REPLAY",
                notice=DEMO_REPLAY_NOTICE,
                scenario_id=EMPTY_SCENARIO_ID,
            )
            self._send_translation_bundle(result, [])
            return
        if client.is_live:
            if inline_b64:
                try:
                    raw_bytes = base64.b64decode(inline_b64, validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise ValueError("inline_base64 is not valid base64") from exc
                if not raw_bytes:
                    raise ValueError("inline_base64 decoded to an empty file")
                if len(raw_bytes) > self.server.max_raw_upload_bytes:
                    raise BodyTooLargeError(
                        f"Uploaded media is {len(raw_bytes) / 1024**2:.1f} MB, above the "
                        f"{self.server.max_raw_upload_bytes / 1024**2:.0f} MB local limit."
                    )
                if len(raw_bytes) > 2 * 1024 * 1024:
                    uploaded = client.upload_file(raw_bytes, filename=filename, mime_type=mime_type)
                    ready = client.wait_for_file_ready(uploaded["id"])
                    job = client.create_translation(model=model, file_id=ready["id"], hint=hint)
                else:
                    job = client.create_translation(
                        model=model,
                        inline_bytes=raw_bytes,
                        mime_type=mime_type,
                        hint=hint,
                    )
            elif url:
                job = client.create_translation(model=model, url=str(url), hint=hint)
            else:
                raise ValueError("Live mode requires either 'url' (https://) or 'inline_base64'")
            result = client.wait_for_translation(job.id) if job.status != "completed" else job
            hearing_replies = body.get("hearing_replies") or []
        else:
            result = client.create_translation(model=model, scenario_id=scenario_id, hint=hint)
            scenario = DEMO_SCENARIOS.get(result.scenario_id or scenario_id, DEMO_SCENARIOS["product_standup"])
            hearing_replies = body.get("hearing_replies") or scenario.get("hearing_replies", [])

        self._send_translation_bundle(result, hearing_replies)

    def _send_translation_bundle(self, result: TranslationResult, hearing_replies: list[Any]) -> None:
        segments = result.segments
        audit = audit_subtitles(segments, confidence=result.confidence)
        turns = merge_meeting_turns(segments, hearing_replies=hearing_replies)
        summary = build_meeting_summary(turns)
        empty = not segments
        self._send_json(
            HTTPStatus.OK,
            {
                "translation": result.to_dict(),
                "audit": audit.to_dict(),
                "meeting_turns": [t.to_dict() for t in turns],
                "meeting_summary": summary.to_dict(),
                "empty": empty,
                "empty_notice": (
                    "No signing segments were detected in this clip. Exports are valid but contain no captions; "
                    "try a clip with clearer signing, add a domain hint, or use a higher IRIS model."
                    if empty
                    else None
                ),
                "exports": {
                    "srt": export_srt(segments),
                    "vtt": export_vtt(
                        segments,
                        header_note=result.notice or f"Generated by SignBridge Studio ({result.model})",
                    ),
                    "markdown": export_markdown_transcript(result, summary=summary),
                },
            },
        )

    def _handle_key_validate(self, body: dict[str, Any]) -> None:
        """Classify a BYOK key locally (format only; no network call, key never echoed)."""
        key = body.get("key", "")
        if not isinstance(key, str):
            raise ValueError("key must be a string")
        info = classify_api_key(key)
        context = str(body.get("context", "browser"))
        ok = info["ok_for_browser"] if context == "browser" else info["ok_for_server"]
        if context == "browser" and info["kind"] == "secret":
            info = dict(info, message="Secret keys (s8k_sk_...) must never be pasted into a browser. Use a publishable key (s8k_pk_...) here, or set SIGN_SPEAK_API_KEY on the server.")
        self._send_json(HTTPStatus.OK, {"ok": bool(ok), "context": context, "key": info, "mode_if_rejected": "DEMO_REPLAY"})

    def _handle_raw_upload(self, query: str) -> None:
        """POST /api/upload?filename=clip.mp4 with raw binary body (streamed to a temp file)."""
        from urllib.parse import parse_qs
        import tempfile

        length_hdr = self.headers.get("Content-Length")
        if length_hdr is None:
            raise ValueError("Content-Length is required for uploads")
        try:
            length = int(length_hdr)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length <= 0:
            raise ValueError("Upload body is empty")
        limit = self.server.max_raw_upload_bytes
        if length > limit:
            # Drain (bounded) so the client reliably receives the 413 instead of a broken pipe.
            self._drain_body()
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {
                    "error": {
                        "code": "payload_too_large",
                        "status_code": 413,
                        "message": f"Upload is {length / 1024**2:.1f} MB, above the {limit / 1024**2:.0f} MB local limit.",
                        "action": "Trim or compress the video, or split it into shorter clips.",
                    }
                },
            )
            return
        params = parse_qs(query)
        filename = os.path.basename((params.get("filename") or ["upload.mp4"])[0]) or "upload.mp4"
        mime_type = (self.headers.get("Content-Type") or "application/octet-stream").split(";")[0].strip()
        client = self.server.client
        tmp = tempfile.NamedTemporaryFile(prefix="signbridge_upload_", suffix=Path(filename).suffix, delete=False)
        received = 0
        try:
            with tmp:
                while received < length:
                    chunk = self.rfile.read(min(UPLOAD_READ_CHUNK, length - received))
                    if not chunk:
                        break
                    received += len(chunk)
                    tmp.write(chunk)
            if received != length:
                raise ValueError("Upload ended before Content-Length bytes were received")
            uploaded = client.upload_file_path(tmp.name, mime_type=mime_type)
            uploaded = dict(uploaded)
            uploaded["filename"] = filename
            uploaded["bytes"] = received
            response: dict[str, Any] = {"file": uploaded, "mode": client.mode}
            if client.is_live:
                ready = client.wait_for_file_ready(str(uploaded["id"]))
                job = client.create_translation(file_id=str(ready["id"]))
                result = client.wait_for_translation(job.id) if job.status != "completed" else job
                segments = result.segments
                audit = audit_subtitles(segments, confidence=result.confidence)
                turns = merge_meeting_turns(segments)
                summary = build_meeting_summary(turns)
                response.update(
                    {
                        "translation": result.to_dict(),
                        "audit": audit.to_dict(),
                        "meeting_turns": [t.to_dict() for t in turns],
                        "meeting_summary": summary.to_dict(),
                        "empty": not segments,
                        "exports": {
                            "srt": export_srt(segments),
                            "vtt": export_vtt(segments, header_note=f"Generated by SignBridge Studio ({result.model})"),
                            "markdown": export_markdown_transcript(result, summary=summary),
                        },
                    }
                )
            self._send_json(HTTPStatus.OK, response)
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass

    def _handle_generate(self, body: dict[str, Any]) -> None:
        text = body.get("text")
        segments = body.get("segments")
        avatar = str(body.get("avatar", "avatar_maya_720p"))
        background = str(body.get("background", "original"))
        background_color = str(body.get("background_color", "#FFFFFF"))
        result = self.server.client.create_generation(
            text=str(text) if text is not None else None,
            segments=segments,
            avatar=avatar,
            background=background,  # type: ignore[arg-type]
            background_color=background_color,
        )
        self._send_json(HTTPStatus.OK, {"generation": result.to_dict()})

    def _handle_speech(self, body: dict[str, Any]) -> None:
        text = str(body.get("text", ""))
        voice = str(body.get("voice", "default-female"))
        if voice not in ("default-female", "default-male"):
            raise ValueError("voice must be 'default-female' or 'default-male'")
        res = self.server.client.synthesize_speech(text, voice=voice)  # type: ignore[arg-type]
        self._send_json(HTTPStatus.OK, res)

    def _handle_feedback(self, body: dict[str, Any]) -> None:
        segment_id = str(body.get("segment_id", ""))
        rating = str(body.get("rating", ""))
        correction = body.get("correction")
        comment = body.get("comment")
        res = self.server.client.submit_feedback(
            segment_id=segment_id,
            rating=rating,  # type: ignore[arg-type]
            correction=str(correction) if correction is not None else None,
            comment=str(comment) if comment is not None else None,
        )
        self._send_json(HTTPStatus.CREATED, {"feedback": res.to_dict()})

    def _handle_realtime(self, body: dict[str, Any]) -> None:
        final_model = str(body.get("final_model", "iris.5.glance"))
        interim_model = str(body.get("interim_model", "iris.5.glimpse"))
        fps = int(body.get("fps", 15))
        if fps not in (15, 30):
            raise ValueError("fps must be 15 or 30")
        enable_sad = bool(body.get("enable_sad", False))
        res = self.server.client.create_realtime_client_secret(
            final_model=final_model,
            interim_model=interim_model,
            fps=fps,  # type: ignore[arg-type]
            enable_sad=enable_sad,
        )
        self._send_json(HTTPStatus.CREATED, res)

    def _handle_export(self, body: dict[str, Any]) -> None:
        fmt = str(body.get("format", "srt")).lower()
        raw_segments = body.get("segments") or []
        if not isinstance(raw_segments, list):
            raise ValueError("segments must be a list")
        segments = [
            TranslationSegment(
                id=str(item.get("id", f"seg_{idx}")),
                start=float(item["start"]),
                end=float(item["end"]),
                text=str(item["text"]),
                corrected=bool(item.get("corrected", False)),
            )
            for idx, item in enumerate(raw_segments, start=1)
        ]
        if fmt == "srt":
            content = export_srt(segments).encode("utf-8")
            self._send_bytes(HTTPStatus.OK, content, "application/x-subrip; charset=utf-8", "signbridge.srt")
            return
        if fmt == "vtt":
            content = export_vtt(segments).encode("utf-8")
            self._send_bytes(HTTPStatus.OK, content, "text/vtt; charset=utf-8", "signbridge.vtt")
            return
        if fmt == "json":
            result = self.server.client.create_translation(scenario_id="product_standup")
            result.segments = segments
            content = export_json(result).encode("utf-8")
            self._send_bytes(HTTPStatus.OK, content, "application/json; charset=utf-8", "signbridge.json")
            return
        if fmt == "md":
            result = self.server.client.create_translation(scenario_id="product_standup")
            result.segments = segments
            turns = merge_meeting_turns(segments)
            summary = build_meeting_summary(turns)
            content = export_markdown_transcript(result, summary=summary).encode("utf-8")
            self._send_bytes(HTTPStatus.OK, content, "text/markdown; charset=utf-8", "signbridge.md")
            return
        raise ValueError(f"Unsupported export format '{fmt}'. Use srt, vtt, md, or json.")

    def _serve_static(self, path: str) -> None:
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        candidate = (self.server.docs_dir / rel).resolve()
        if not str(candidate).startswith(str(self.server.docs_dir)) or not candidate.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": {"message": "Not found"}})
            return
        mime, _ = mimetypes.guess_type(str(candidate))
        if candidate.suffix.lower() in (".html", ".htm"):
            html = candidate.read_text(encoding="utf-8")
            marker = "<head>"
            inject = "<head>\n  <script>window.__SIGNBRIDGE_SERVER__ = true;</script>"
            if marker in html and "window.__SIGNBRIDGE_SERVER__ = true" not in html:
                html = html.replace(marker, inject, 1)
            self._send_bytes(HTTPStatus.OK, html.encode("utf-8"), "text/html; charset=utf-8")
            return
        self._send_bytes(
            HTTPStatus.OK,
            candidate.read_bytes(),
            f"{mime or 'application/octet-stream'}; charset=utf-8" if (mime or "").startswith("text/") else (mime or "application/octet-stream"),
        )


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    client: SignSpeakClient | None = None,
    docs_dir: Path | None = None,
) -> SignBridgeServer:
    return SignBridgeServer((host, port), client=client, docs_dir=docs_dir)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run SignBridge Studio local web server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    srv = create_server(host=args.host, port=args.port)
    print(f"SignBridge Studio running at http://{args.host}:{args.port} (mode={srv.client.mode})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
