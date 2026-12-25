"""Official Sign-Speak REST API v1 Client (OpenAPI 3.2.0) with deterministic DEMO_REPLAY mode.

Base URL: https://api.sign-speak.com/v1
Auth:     Authorization: Bearer s8k_sk_... (or s8k_pk_...)
"""

from __future__ import annotations

import base64
import datetime as _dt
import email.utils
import http.client
import io
import json
import mimetypes
import math
import random
import re
import socket
import ssl
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterable, Iterator, Literal

from .models import (
    DEFAULT_SLG_MODEL,
    DEFAULT_SLR_MODEL,
    DEFAULT_TTS_MODEL,
    DEMO_REPLAY_NOTICE,
    IRIS_MODELS,
    AvatarInfo,
    BackgroundMode,
    FeedbackResult,
    GenerationResult,
    ResponseFormat,
    RunMode,
    TranslationResult,
    TranslationSegment,
    UsageReport,
)
from .replay_fixtures import DEMO_AVATARS, build_demo_translation, build_demo_usage

DEFAULT_BASE_URL = "https://api.sign-speak.com/v1"


# Official Sign-Speak size limits (https://docs.sign-speak.com/guides/limits.md)
MAX_FILE_UPLOAD_BYTES = 10 * 1024**3  # POST /v1/files: 10 GB, larger -> 413
MAX_INLINE_BYTES = 100 * 1024**2  # inline `data` input: 100 MB decoded
MAX_URL_INPUT_BYTES = 2 * 1024**3  # url input: 2 GB
UPLOAD_CHUNK_BYTES = 1024 * 1024

_KEY_RE = re.compile(r"^s8k_(sk|pk|admin|cs)_([A-Za-z0-9_\-]+)$")
_SECRET_TOKEN_RE = re.compile(r"s8k_(?:sk|pk|admin|cs)_[A-Za-z0-9_\-]+")

KeyKind = Literal["secret", "publishable", "admin", "client_secret", "missing", "invalid"]


def redact_secrets(text: str) -> str:
    """Replace any Sign-Speak key material in text with a non-reversible marker."""
    return _SECRET_TOKEN_RE.sub(lambda m: m.group(0).split("_")[0] + "_" + m.group(0).split("_")[1] + "_[REDACTED]", text)


def classify_api_key(key: str | None) -> dict[str, Any]:
    """Classify a BYOK key by prefix/format WITHOUT ever returning the key text.

    Returns {kind, ok_for_server, ok_for_browser, message}.
    """
    raw = (key or "").strip()
    if not raw:
        return {
            "kind": "missing",
            "ok_for_server": False,
            "ok_for_browser": False,
            "message": "No key provided. SignBridge runs in deterministic DEMO_REPLAY mode.",
        }
    m = _KEY_RE.match(raw)
    if not m or len(m.group(2)) < 3 or any(ch.isspace() for ch in raw):
        hint = ""
        if raw.startswith("s8k_"):
            hint = " The prefix looks right but the key body is malformed (check for spaces, truncation or typos)."
        return {
            "kind": "invalid",
            "ok_for_server": False,
            "ok_for_browser": False,
            "message": (
                "Invalid key format: Sign-Speak keys start with s8k_sk_ (server secret) or s8k_pk_ "
                "(browser publishable)." + hint + " Falling back to DEMO_REPLAY is always available."
            ),
        }
    kind_map = {"sk": "secret", "pk": "publishable", "admin": "admin", "cs": "client_secret"}
    kind = kind_map[m.group(1)]
    if kind == "secret":
        msg = "Secret key format OK (server-side live mode)."
    elif kind == "publishable":
        msg = "Publishable key format OK (browser BYOK or server live mode; /usage is not available to s8k_pk_ keys)."
    elif kind == "admin":
        msg = "Admin keys (s8k_admin_) only work on /admin/* and cannot run inference. Use s8k_sk_ or s8k_pk_."
    else:
        msg = "Client secrets (s8k_cs_) only open one real-time call. Use s8k_sk_ or s8k_pk_ for REST calls."
    return {
        "kind": kind,
        "ok_for_server": kind in ("secret", "publishable"),
        "ok_for_browser": kind == "publishable",
        "message": msg,
    }


def parse_retry_after(value: str | None, now: float | None = None) -> float | None:
    """Parse Retry-After as delta-seconds or HTTP-date. Returns seconds (>=0) or None."""
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    try:
        secs = float(v)
        if math.isnan(secs) or math.isinf(secs):
            return None
        return max(0.0, secs)
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(v)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    ref = time.time() if now is None else now
    return max(0.0, dt.timestamp() - ref)


def parse_reset_header(value: str | None) -> float | None:
    """Parse x-ratelimit-reset-requests like '12s', '500ms', '1m' or plain seconds."""
    if not value:
        return None
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$", value)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2) or "s"
    return num * {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}[unit]


class SignSpeakAPIError(RuntimeError):
    """Structured error matching Sign-Speak API Error schema."""

    def __init__(
        self,
        message: str,
        status_code: int = 0,
        error_type: str = "api_error",
        code: str = "unknown_error",
        param: str | None = None,
        *,
        retry_after_sec: float | None = None,
        attempts: int | None = None,
        action: str | None = None,
    ) -> None:
        super().__init__(redact_secrets(message))
        self.status_code = status_code
        self.error_type = error_type
        self.code = code
        self.param = param
        self.retry_after_sec = retry_after_sec
        self.attempts = attempts
        self.action = action

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "status_code": self.status_code,
            "type": self.error_type,
            "code": self.code,
            "message": redact_secrets(str(self)),
            "param": self.param,
        }
        if self.retry_after_sec is not None:
            data["retry_after_sec"] = round(self.retry_after_sec, 3)
        if self.attempts is not None:
            data["attempts"] = self.attempts
        if self.action:
            data["action"] = self.action
        return data


def build_multipart_file_upload(
    file_bytes: bytes,
    filename: str,
    mime_type: str = "video/mp4",
    purpose: Literal["input", "fine_tune"] = "input",
    boundary: str | None = None,
    max_bytes: int = MAX_FILE_UPLOAD_BYTES,
) -> tuple[bytes, str]:
    """Build multipart/form-data payload with 'purpose' STRICTLY BEFORE 'file'.

    Per official Sign-Speak docs (/api-reference/files/upload-a-file):
    'Send the purpose part before the file part; a request with file first gets 400
    before any bytes are stored.'
    """
    if purpose not in ("input", "fine_tune"):
        raise ValueError(f"Unsupported purpose: {purpose}")
    if not file_bytes:
        raise ValueError("file_bytes cannot be empty")
    if len(file_bytes) > max_bytes:
        raise SignSpeakAPIError(
            f"Upload is {len(file_bytes)} bytes, above the {max_bytes} byte limit for POST /v1/files.",
            status_code=413,
            error_type="invalid_request_error",
            code="payload_too_large",
            param="file",
            action="Trim or compress the media, or split it into clips under the limit.",
        )
    safe_name = os.path.basename(filename).replace('"', "_").replace("\r", "_").replace("\n", "_") or "upload.mp4"
    bnd = boundary or f"----SignBridgeBoundary{uuid.uuid4().hex}"
    parts: list[bytes] = [
        f"--{bnd}\r\n".encode("ascii"),
        b'Content-Disposition: form-data; name="purpose"\r\n\r\n',
        purpose.encode("utf-8"),
        b"\r\n",
        f"--{bnd}\r\n".encode("ascii"),
        (
            f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
            f"Content-Type: {mime_type}\r\n\r\n"
        ).encode("utf-8"),
        file_bytes,
        b"\r\n",
        f"--{bnd}--\r\n".encode("ascii"),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={bnd}"


def _multipart_envelope(
    filename: str,
    mime_type: str,
    purpose: str,
    boundary: str | None = None,
) -> tuple[bytes, bytes, str]:
    """Return (prefix, suffix, content_type) with 'purpose' STRICTLY BEFORE 'file'."""
    if purpose not in ("input", "fine_tune"):
        raise ValueError(f"Unsupported purpose: {purpose}")
    safe_name = os.path.basename(filename).replace('"', "_").replace("\r", "_").replace("\n", "_") or "upload.mp4"
    bnd = boundary or f"----SignBridgeBoundary{uuid.uuid4().hex}"
    prefix = b"".join(
        [
            f"--{bnd}\r\n".encode("ascii"),
            b'Content-Disposition: form-data; name="purpose"\r\n\r\n',
            purpose.encode("utf-8"),
            b"\r\n",
            f"--{bnd}\r\n".encode("ascii"),
            (
                f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
                f"Content-Type: {mime_type}\r\n\r\n"
            ).encode("utf-8"),
        ]
    )
    suffix = f"\r\n--{bnd}--\r\n".encode("ascii")
    return prefix, suffix, f"multipart/form-data; boundary={bnd}"


class ChunkedMultipartBody:
    """Re-iterable, chunked multipart body: streams the file from disk/IO in fixed-size
    chunks (never loads a multi-GB upload twice) while keeping `purpose` before `file`.

    ``__len__`` gives the exact Content-Length; ``__iter__`` yields chunks and can be
    replayed for safe retries because it re-reads from the stored source.
    """

    def __init__(
        self,
        prefix: bytes,
        source: bytes | BinaryIO,
        size: int,
        suffix: bytes,
        chunk_size: int = UPLOAD_CHUNK_BYTES,
    ) -> None:
        self.prefix = prefix
        self.source = source
        self.size = int(size)
        self.suffix = suffix
        self.chunk_size = max(4096, int(chunk_size))

    def __len__(self) -> int:
        return len(self.prefix) + self.size + len(self.suffix)

    def __iter__(self) -> Iterator[bytes]:
        yield self.prefix
        if isinstance(self.source, (bytes, bytearray)):
            view = memoryview(self.source)
            for off in range(0, len(view), self.chunk_size):
                yield bytes(view[off : off + self.chunk_size])
        else:
            self.source.seek(0)
            remaining = self.size
            while remaining > 0:
                chunk = self.source.read(min(self.chunk_size, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
        yield self.suffix

    def to_bytes(self) -> bytes:
        return b"".join(self)


def build_chunked_multipart_upload(
    source: bytes | BinaryIO,
    size: int,
    filename: str,
    mime_type: str = "video/mp4",
    purpose: Literal["input", "fine_tune"] = "input",
    boundary: str | None = None,
    chunk_size: int = UPLOAD_CHUNK_BYTES,
) -> tuple[ChunkedMultipartBody, str]:
    prefix, suffix, ctype = _multipart_envelope(filename, mime_type, purpose, boundary)
    return ChunkedMultipartBody(prefix, source, size, suffix, chunk_size), ctype


TransportFn = Callable[[urllib.request.Request, float], tuple[int, dict[str, str], bytes]]


class _BodyRequest(urllib.request.Request):
    """urllib.request.Request that may carry a ChunkedMultipartBody instead of bytes."""

    stream_body: ChunkedMultipartBody | None = None


def _streaming_transport(req: _BodyRequest, timeout: float) -> tuple[int, dict[str, str], bytes]:
    """Send a ChunkedMultipartBody with http.client, writing chunk-by-chunk (bounded memory)."""
    parts = urllib.parse.urlsplit(req.full_url)
    conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    kwargs: dict[str, Any] = {"timeout": timeout}
    if parts.scheme == "https":
        kwargs["context"] = ssl.create_default_context()
    conn = conn_cls(parts.hostname or "localhost", parts.port, **kwargs)
    body = req.stream_body
    assert body is not None
    try:
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        conn.putrequest(req.get_method(), path, skip_accept_encoding=True)
        for k, v in req.header_items():
            conn.putheader(k, v)
        conn.putheader("Content-Length", str(len(body)))
        conn.endheaders()
        for chunk in body:
            conn.send(chunk)
        resp = conn.getresponse()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        return int(resp.status), headers, resp.read()
    finally:
        conn.close()


def _default_transport(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
    """Default transport. Transient failures raise SignSpeakAPIError(code='network_error'|'timeout')."""
    try:
        if isinstance(req, _BodyRequest) and req.stream_body is not None:
            return _streaming_transport(req, timeout)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", resp.getcode()))
            headers = {k.lower(): v for k, v in resp.headers.items()}
            body = resp.read()
            return status, headers, body
    except urllib.error.HTTPError as exc:
        headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        try:
            body = exc.read() if exc.fp is not None else b""
        except OSError:
            body = b""
        return int(exc.code), headers, body
    except (socket.timeout, TimeoutError) as exc:
        raise SignSpeakAPIError(
            f"Sign-Speak API request timed out after {timeout:g}s.",
            status_code=0,
            error_type="api_error",
            code="timeout",
        ) from exc
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise SignSpeakAPIError(
                f"Sign-Speak API request timed out after {timeout:g}s.",
                status_code=0,
                error_type="api_error",
                code="timeout",
            ) from exc
        raise SignSpeakAPIError(
            f"Network error contacting Sign-Speak API: {reason}",
            status_code=0,
            error_type="api_error",
            code="network_error",
        ) from exc
    except (http.client.HTTPException, ConnectionError, ssl.SSLError, OSError) as exc:
        raise SignSpeakAPIError(
            f"Network error contacting Sign-Speak API: {type(exc).__name__}: {exc}",
            status_code=0,
            error_type="api_error",
            code="network_error",
        ) from exc


def _usage_start_time_unix(start_time: str | int | float | None) -> int:
    """Normalize a /v1/usage start_time to Unix seconds (default: 30 days ago, UTC)."""
    if start_time is None:
        return int((_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=30)).timestamp())
    if isinstance(start_time, (int, float)):
        return int(start_time)
    text = str(start_time).strip()
    if text.isdigit():
        return int(text)
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = _dt.datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError("start_time must be Unix seconds or an ISO-8601 datetime") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return int(dt.timestamp())


class SignSpeakClient:
    """Dual-mode client for Sign-Speak REST API v1.

    - Live mode activates automatically when api_key or SIGN_SPEAK_API_KEY env var is set.
    - DEMO_REPLAY mode activates cleanly when no key is present ($0 offline demo).
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 30.0,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        transport: TransportFn | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        *,
        backoff_max: float = 8.0,
        jitter: float = 0.25,
        max_retry_after: float = 30.0,
        max_upload_bytes: int | None = None,
        upload_chunk_bytes: int = UPLOAD_CHUNK_BYTES,
        rng: Callable[[], float] = random.random,
    ) -> None:
        resolved_key = api_key if api_key is not None else os.environ.get("SIGN_SPEAK_API_KEY", "").strip()
        self.api_key: str | None = resolved_key or None
        self.base_url: str = (base_url or os.environ.get("SIGN_SPEAK_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = max(0.1, float(timeout))
        self.max_retries = max(0, int(max_retries))
        self.backoff_base = max(0.0, float(backoff_base))
        self.backoff_max = max(self.backoff_base, float(backoff_max))
        self.jitter = min(1.0, max(0.0, float(jitter)))
        self.max_retry_after = max(0.0, float(max_retry_after))
        env_cap = os.environ.get("SIGNBRIDGE_MAX_UPLOAD_BYTES", "").strip()
        if max_upload_bytes is None and env_cap.isdigit():
            max_upload_bytes = int(env_cap)
        self.max_upload_bytes = min(MAX_FILE_UPLOAD_BYTES, int(max_upload_bytes or MAX_FILE_UPLOAD_BYTES))
        self.upload_chunk_bytes = max(4096, int(upload_chunk_bytes))
        self._transport: TransportFn = transport or _default_transport
        self._rng = rng
        self._sleep = sleep_fn

    @property
    def key_info(self) -> dict[str, Any]:
        """Key classification (never includes key text)."""
        return classify_api_key(self.api_key)

    @property
    def is_live(self) -> bool:
        return self.api_key is not None

    @property
    def mode(self) -> RunMode:
        return "live" if self.is_live else "DEMO_REPLAY"

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": "SignBridgeStudio/1.0 (+IRIS5-Hackathon)",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if extra:
            headers.update(extra)
        return headers

    def _request_raw(
        self,
        method: str,
        path: str,
        *,
        body: bytes | ChunkedMultipartBody | None = None,
        headers: dict[str, str] | None = None,
        idempotent: bool = False,
    ) -> tuple[int, dict[str, str], bytes]:
        if not self.is_live:
            raise SignSpeakAPIError(
                "Attempted live HTTP call while in DEMO_REPLAY mode.",
                status_code=401,
                error_type="authentication_error",
                code="missing_api_key",
                action="Set SIGN_SPEAK_API_KEY (s8k_sk_...) or continue in DEMO_REPLAY mode.",
            )
        key_info = classify_api_key(self.api_key)
        if not key_info["ok_for_server"]:
            raise SignSpeakAPIError(
                f"Configured SIGN_SPEAK_API_KEY is not usable for REST calls: {key_info['message']}",
                status_code=401,
                error_type="authentication_error",
                code="invalid_key_format" if key_info["kind"] == "invalid" else "wrong_key_type",
                action="Fix SIGN_SPEAK_API_KEY or unset it to run DEMO_REPLAY.",
            )
        url = f"{self.base_url}/{path.lstrip('/')}"
        req_headers = self._auth_headers(headers)
        method_u = method.upper()
        # Retries are safe for GET/HEAD, or when an Idempotency-Key pins the operation.
        if (idempotent or method_u in ("GET", "HEAD")) and "Idempotency-Key" not in req_headers:
            if idempotent:
                req_headers["Idempotency-Key"] = str(uuid.uuid4())
        retry_safe = idempotent or method_u in ("GET", "HEAD") or "Idempotency-Key" in req_headers

        attempt = 0
        while True:
            req = _BodyRequest(url=url, headers=req_headers, method=method_u)
            if isinstance(body, ChunkedMultipartBody):
                req.stream_body = body
            else:
                req.data = body
            attempts_made = attempt + 1
            try:
                status, resp_headers, resp_body = self._transport(req, self.timeout)
            except SignSpeakAPIError as exc:
                if exc.code in ("timeout", "network_error"):
                    if retry_safe and attempt < self.max_retries:
                        self._sleep(self._backoff_delay(attempt))
                        attempt += 1
                        continue
                    raise SignSpeakAPIError(
                        f"{exc} Gave up after {attempts_made} attempt(s).",
                        status_code=504 if exc.code == "timeout" else 503,
                        error_type="api_error",
                        code=exc.code,
                        attempts=attempts_made,
                        action="Check connectivity and retry; DEMO_REPLAY mode works fully offline.",
                    ) from exc
                raise
            except (socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
                # Custom transports may raise raw network errors; normalise them.
                is_timeout = isinstance(exc, (socket.timeout, TimeoutError))
                if retry_safe and attempt < self.max_retries:
                    self._sleep(self._backoff_delay(attempt))
                    attempt += 1
                    continue
                raise SignSpeakAPIError(
                    f"{'Timeout' if is_timeout else 'Network error'} contacting Sign-Speak API "
                    f"({type(exc).__name__}). Gave up after {attempts_made} attempt(s).",
                    status_code=504 if is_timeout else 503,
                    error_type="api_error",
                    code="timeout" if is_timeout else "network_error",
                    attempts=attempts_made,
                    action="Check connectivity and retry; DEMO_REPLAY mode works fully offline.",
                ) from exc

            if status == 429:
                err = self._parse_error(status, resp_body)
                if err.code == "quota_exceeded":
                    # Docs: quota_exceeded carries no Retry-After; retrying will not help.
                    err.status_code = 429
                    err.attempts = attempts_made
                    err.action = "Quota exhausted: check GET /v1/usage or wait for the rolling 30-day window."
                    raise err
                wait = parse_retry_after(resp_headers.get("retry-after"))
                if wait is None:
                    wait = parse_reset_header(resp_headers.get("x-ratelimit-reset-requests"))
                if wait is not None and wait > self.max_retry_after:
                    raise SignSpeakAPIError(
                        f"Sign-Speak rate limit hit (HTTP 429); server asked to wait {wait:g}s, "
                        f"above the {self.max_retry_after:g}s retry cap.",
                        status_code=429,
                        error_type="rate_limit_error",
                        code="rate_limited",
                        retry_after_sec=wait,
                        attempts=attempts_made,
                        action=f"Retry after {wait:g}s or switch to DEMO_REPLAY.",
                    )
                if attempt < self.max_retries:
                    delay = wait if wait is not None else self._backoff_delay(attempt)
                    self._sleep(max(0.0, min(delay, self.max_retry_after)))
                    attempt += 1
                    continue
                raise SignSpeakAPIError(
                    f"Sign-Speak rate limit (HTTP 429) persisted after {attempts_made} attempt(s).",
                    status_code=429,
                    error_type="rate_limit_error",
                    code=err.code if err.code != f"http_{status}" else "rate_limited",
                    retry_after_sec=wait,
                    attempts=attempts_made,
                    action="Wait briefly and retry, or switch to DEMO_REPLAY.",
                )

            if status in (500, 502, 503, 504) and retry_safe and attempt < self.max_retries:
                wait = parse_retry_after(resp_headers.get("retry-after"))
                delay = min(wait, self.max_retry_after) if wait is not None else self._backoff_delay(attempt)
                self._sleep(max(0.0, delay))
                attempt += 1
                continue

            if status >= 400:
                err = self._parse_error(status, resp_body)
                err.attempts = attempts_made
                if status == 401:
                    err.action = "Key missing, malformed or revoked: re-copy the key from the Sign-Speak dashboard, or use DEMO_REPLAY."
                elif status == 403:
                    err.action = "Wrong key type for this endpoint (e.g. s8k_pk_ cannot read /usage; s8k_admin_ cannot run inference). Use the right key type, or fall back to DEMO_REPLAY."
                elif status == 413:
                    err.action = "Payload too large: upload via POST /v1/files (up to 10 GB) or trim the media."
                raise err
            return status, resp_headers, resp_body

    def _backoff_delay(self, attempt: int) -> float:
        """Bounded exponential backoff with symmetric jitter."""
        base = min(self.backoff_max, self.backoff_base * (2**attempt))
        if self.jitter <= 0:
            return base
        factor = 1.0 + self.jitter * (2.0 * self._rng() - 1.0)
        return max(0.0, min(self.backoff_max, base * factor))

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        idempotent: bool = False,
    ) -> dict[str, Any]:
        headers = dict(extra_headers or {})
        body: bytes | None = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        _, _, resp_body = self._request_raw(
            method,
            path,
            body=body,
            headers=headers,
            idempotent=idempotent,
        )
        if not resp_body:
            return {}
        try:
            parsed = json.loads(resp_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SignSpeakAPIError(
                "Sign-Speak API returned a non-JSON response.",
                status_code=502,
                error_type="api_error",
                code="invalid_response",
            ) from exc
        return parsed if isinstance(parsed, dict) else {"data": parsed}

    @staticmethod
    def _parse_error(status: int, body: bytes) -> SignSpeakAPIError:
        try:
            parsed = json.loads(body.decode("utf-8"))
            err = parsed.get("error", parsed) if isinstance(parsed, dict) else {}
            if isinstance(err, dict):
                return SignSpeakAPIError(
                    str(err.get("message") or f"Sign-Speak API HTTP {status}"),
                    status_code=status,
                    error_type=str(err.get("type") or "api_error"),
                    code=str(err.get("code") or f"http_{status}"),
                    param=err.get("param"),
                )
        except Exception:
            pass
        snippet = body.decode("utf-8", errors="replace")[:300]
        return SignSpeakAPIError(
            f"Sign-Speak API HTTP {status}: {snippet}",
            status_code=status,
            error_type="api_error",
            code=f"http_{status}",
        )

    # ------------------------------------------------------------------
    # Files API: POST /v1/files, GET /v1/files/{file_id}
    # ------------------------------------------------------------------
    def upload_file(
        self,
        file_bytes: bytes,
        filename: str,
        mime_type: str = "video/mp4",
        purpose: Literal["input", "fine_tune"] = "input",
    ) -> dict[str, Any]:
        if not file_bytes:
            raise ValueError("file_bytes cannot be empty")
        self._check_upload_size(len(file_bytes), filename)
        if not self.is_live:
            return self._demo_upload(len(file_bytes), mime_type, purpose)
        body, content_type = build_chunked_multipart_upload(
            source=file_bytes,
            size=len(file_bytes),
            filename=filename,
            mime_type=mime_type,
            purpose=purpose,
            chunk_size=self.upload_chunk_bytes,
        )
        _, _, resp_body = self._request_raw(
            "POST",
            "/files",
            body=body,
            headers={"Content-Type": content_type},
            idempotent=True,
        )
        return self._decode_json(resp_body)

    def upload_file_path(
        self,
        path: str | os.PathLike[str],
        mime_type: str | None = None,
        purpose: Literal["input", "fine_tune"] = "input",
    ) -> dict[str, Any]:
        """Stream a (possibly multi-GB) file from disk to POST /v1/files in chunks.

        Validates existence and size BEFORE opening a connection, and never buffers the
        whole file in memory. Retries replay the stream from the start.
        """
        fpath = Path(path)
        if not fpath.is_file():
            raise ValueError(f"Upload path is not a file: {fpath.name}")
        size = fpath.stat().st_size
        if size == 0:
            raise ValueError("Upload file is empty")
        self._check_upload_size(size, fpath.name)
        guessed = mime_type or mimetypes.guess_type(fpath.name)[0] or "application/octet-stream"
        if not self.is_live:
            return self._demo_upload(size, guessed, purpose)
        with fpath.open("rb") as fh:
            body, content_type = build_chunked_multipart_upload(
                source=fh,
                size=size,
                filename=fpath.name,
                mime_type=guessed,
                purpose=purpose,
                chunk_size=self.upload_chunk_bytes,
            )
            _, _, resp_body = self._request_raw(
                "POST",
                "/files",
                body=body,
                headers={"Content-Type": content_type},
                idempotent=True,
            )
        return self._decode_json(resp_body)

    def _check_upload_size(self, size: int, filename: str) -> None:
        if size > self.max_upload_bytes:
            raise SignSpeakAPIError(
                f"'{os.path.basename(filename)}' is {size / 1024**2:.1f} MB, above the "
                f"{self.max_upload_bytes / 1024**2:.0f} MB upload limit.",
                status_code=413,
                error_type="invalid_request_error",
                code="payload_too_large",
                param="file",
                action="Trim/compress the video or split it into shorter clips.",
            )

    @staticmethod
    def _demo_upload(size: int, mime_type: str, purpose: str) -> dict[str, Any]:
        return {
            "id": f"file_demo_{uuid.uuid4().hex[:8]}",
            "object": "file",
            "bytes": size,
            "status": "ready",
            "mime_type": mime_type,
            "duration_sec": 34.8,
            "purpose": purpose,
            "created_at": int(time.time()),
            "mode": "DEMO_REPLAY",
            "notice": DEMO_REPLAY_NOTICE,
        }

    @staticmethod
    def _decode_json(resp_body: bytes) -> dict[str, Any]:
        if not resp_body:
            return {}
        try:
            parsed = json.loads(resp_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SignSpeakAPIError(
                "Sign-Speak API returned a non-JSON response.",
                status_code=502,
                error_type="api_error",
                code="invalid_response",
            ) from exc
        return parsed if isinstance(parsed, dict) else {"data": parsed}

    def get_file(self, file_id: str) -> dict[str, Any]:
        if not self.is_live:
            return {
                "id": file_id,
                "object": "file",
                "status": "ready",
                "mode": "DEMO_REPLAY",
                "notice": DEMO_REPLAY_NOTICE,
            }
        return self._request_json("GET", f"/files/{urllib.parse.quote(file_id, safe='')}")

    def wait_for_file_ready(
        self,
        file_id: str,
        poll_interval: float = 1.0,
        max_wait_sec: float = 60.0,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max_wait_sec
        while True:
            info = self.get_file(file_id)
            status = info.get("status")
            if status == "ready":
                return info
            if status == "rejected":
                err = info.get("error") or {}
                raise SignSpeakAPIError(
                    str(err.get("message") or f"File {file_id} was rejected"),
                    status_code=422,
                    error_type="invalid_request_error",
                    code=str(err.get("code") or "file_rejected"),
                )
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for file {file_id} to become ready")
            self._sleep(poll_interval)

    # ------------------------------------------------------------------
    # Sign Translations API: /v1/sign/translations
    # ------------------------------------------------------------------
    def create_translation(
        self,
        *,
        model: str = DEFAULT_SLR_MODEL,
        file_id: str | None = None,
        url: str | None = None,
        inline_bytes: bytes | None = None,
        mime_type: str = "video/mp4",
        hint: str | None = None,
        response_format: ResponseFormat = "json",
        scenario_id: str = "product_standup",
    ) -> TranslationResult:
        if model not in IRIS_MODELS:
            raise ValueError(f"Unsupported SLR model '{model}'. Choose from: {', '.join(IRIS_MODELS)}")

        if not self.is_live:
            return build_demo_translation(scenario_id=scenario_id, model=model)

        provided = sum(x is not None for x in (file_id, url, inline_bytes))
        if provided != 1:
            raise ValueError("Provide exactly one of file_id, url, or inline_bytes")

        input_obj: dict[str, Any]
        if file_id is not None:
            input_obj = {"file_id": file_id}
        elif url is not None:
            if not url.startswith("https://"):
                raise ValueError("Sign-Speak URL inputs must use https://")
            input_obj = {"url": url}
        else:
            assert inline_bytes is not None
            if not inline_bytes:
                raise ValueError("inline_bytes cannot be empty")
            if len(inline_bytes) > MAX_INLINE_BYTES:
                raise SignSpeakAPIError(
                    f"Inline input is {len(inline_bytes) / 1024**2:.1f} MB; Sign-Speak allows up to 100 MB inline.",
                    status_code=413,
                    error_type="invalid_request_error",
                    code="payload_too_large",
                    param="input.data",
                    action="Upload with POST /v1/files (up to 10 GB) and pass file_id instead.",
                )
            input_obj = {
                "data": base64.b64encode(inline_bytes).decode("ascii"),
                "mime_type": mime_type,
            }

        payload: dict[str, Any] = {
            "model": model,
            "input": input_obj,
            "response_format": response_format,
        }
        if hint:
            payload["hint"] = hint.strip()

        raw = self._request_json("POST", "/sign/translations", payload=payload, idempotent=True)
        return self._parse_translation(raw, mode="live")

    def get_translation(self, translation_id: str) -> TranslationResult:
        if not self.is_live:
            return build_demo_translation(scenario_id="product_standup")
        raw = self._request_json(
            "GET",
            f"/sign/translations/{urllib.parse.quote(translation_id, safe='')}",
        )
        return self._parse_translation(raw, mode="live")

    def cancel_translation(self, translation_id: str) -> TranslationResult:
        if not self.is_live:
            res = build_demo_translation(scenario_id="product_standup")
            res.id = translation_id
            res.status = "canceled"
            return res
        raw = self._request_json(
            "POST",
            f"/sign/translations/{urllib.parse.quote(translation_id, safe='')}/cancel",
        )
        return self._parse_translation(raw, mode="live")

    def wait_for_translation(
        self,
        translation_id: str,
        poll_interval: float = 1.5,
        max_wait_sec: float = 180.0,
    ) -> TranslationResult:
        deadline = time.monotonic() + max_wait_sec
        while True:
            result = self.get_translation(translation_id)
            if result.status == "completed":
                return result
            if result.status in ("failed", "canceled"):
                raise SignSpeakAPIError(
                    f"Translation {translation_id} ended with status '{result.status}'",
                    status_code=500,
                    error_type="api_error",
                    code=f"translation_{result.status}",
                )
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out polling translation {translation_id}")
            self._sleep(poll_interval)

    @staticmethod
    @staticmethod
    def _coerce_time(value: Any, default: float = 0.0) -> float:
        try:
            out = float(value)
        except (TypeError, ValueError):
            return default
        if math.isnan(out) or math.isinf(out):
            return default
        return max(0.0, out)

    @classmethod
    def normalize_segments(cls, raw_segments: Any, prefix: str = "seg") -> list[TranslationSegment]:
        """Convert API segments defensively: skip non-dicts / empty-text rows, repair bad times.

        Guarantees finite, non-negative, ordered (end >= start) timestamps and non-empty ids,
        so downstream SRT/VTT/audit code can never see NaN, None or negative values.
        """
        out: list[TranslationSegment] = []
        if not isinstance(raw_segments, list):
            return out
        for idx, seg in enumerate(raw_segments, start=1):
            if not isinstance(seg, dict):
                continue
            text = seg.get("text")
            text_s = " ".join(str(text).split()) if text is not None else ""
            if not text_s:
                continue  # empty signing segment -> no caption
            start = cls._coerce_time(seg.get("start"), 0.0)
            end = cls._coerce_time(seg.get("end"), start)
            if end < start:
                end = start
            seg_id = seg.get("id")
            out.append(
                TranslationSegment(
                    id=str(seg_id) if seg_id not in (None, "") else f"{prefix}_{idx:02d}",
                    start=start,
                    end=end,
                    text=text_s,
                )
            )
        out.sort(key=lambda s_: (s_.start, s_.end))
        return out

    @classmethod
    def _parse_translation(cls, raw: dict[str, Any], mode: RunMode) -> TranslationResult:
        segments = cls.normalize_segments(raw.get("segments") or [])
        conf: float | None = None
        if raw.get("confidence") is not None:
            try:
                c = float(raw["confidence"])
                conf = None if (math.isnan(c) or math.isinf(c)) else min(1.0, max(0.0, c))
            except (TypeError, ValueError):
                conf = None
        status = raw.get("status", "queued")
        if status not in ("queued", "running", "completed", "failed", "canceled"):
            status = "queued"
        text = raw.get("text")
        if text is None and segments:
            text = " ".join(s_.text for s_ in segments)
        return TranslationResult(
            id=str(raw.get("id", "")),
            object=str(raw.get("object", "sign.translation")),
            model=str(raw.get("model", DEFAULT_SLR_MODEL)),
            status=status,
            sign_language=str(raw.get("sign_language", "ase")),
            language=str(raw.get("language", "en")),
            text=str(text) if text is not None else ("" if status == "completed" else None),
            confidence=conf,
            segments=segments,
            caption_file=raw.get("caption_file"),
            usage=raw.get("usage"),
            created_at=int(cls._coerce_time(raw.get("created_at"), 0)),
            completed_at=int(cls._coerce_time(raw["completed_at"], 0)) if raw.get("completed_at") is not None else None,
            mode=mode,
            notice=None if mode == "live" else DEMO_REPLAY_NOTICE,
        )

    # ------------------------------------------------------------------
    # Sign Generations API: /v1/sign/generations (Text/Segments -> ASL Avatar)
    # ------------------------------------------------------------------
    def create_generation(
        self,
        *,
        text: str | None = None,
        segments: list[dict[str, Any]] | None = None,
        file_id: str | None = None,
        model: str = DEFAULT_SLG_MODEL,
        avatar: str = "avatar_maya_720p",
        size: Literal["720p"] = "720p",
        background: BackgroundMode = "original",
        background_color: str = "#FFFFFF",
    ) -> GenerationResult:
        provided = sum(x is not None for x in (text, segments, file_id))
        if provided != 1:
            raise ValueError("Provide exactly one of text, segments, or file_id")

        if not self.is_live:
            now = int(time.time())
            demo_segs: list[TranslationSegment] = []
            if text is not None:
                clean = text.strip()
                if not clean:
                    raise ValueError("text cannot be empty")
                dur = max(2.5, round(len(clean) / 14.0, 2))
                demo_segs = [TranslationSegment(id="slg_seg_01", start=0.0, end=dur, text=clean)]
            elif segments is not None:
                for idx, item in enumerate(segments, start=1):
                    demo_segs.append(
                        TranslationSegment(
                            id=f"slg_seg_{idx:02d}",
                            start=float(item["start"]),
                            end=float(item["end"]),
                            text=str(item["text"]),
                        )
                    )
            else:
                demo_segs = [
                    TranslationSegment(
                        id="slg_seg_01",
                        start=0.0,
                        end=4.0,
                        text=f"Signed avatar output for file {file_id}",
                    )
                ]
            return GenerationResult(
                id=f"slggen_demo_{uuid.uuid4().hex[:8]}",
                object="sign.generation",
                model=model,
                status="completed",
                avatar=avatar,
                size=size,
                background=background,
                background_color=background_color if background == "solid" else None,
                output={
                    "file_id": f"file_demo_avatar_{uuid.uuid4().hex[:6]}",
                    "url": None,
                    "expires_at": now + 3600,
                    "mime_type": "video/mp4",
                    "duration_sec": demo_segs[-1].end if demo_segs else 0.0,
                    "demo_note": DEMO_REPLAY_NOTICE,
                },
                segments=demo_segs,
                usage={"output_seconds": demo_segs[-1].end if demo_segs else 0.0},
                created_at=now,
                completed_at=now + 1,
                mode="DEMO_REPLAY",
                notice=DEMO_REPLAY_NOTICE,
            )

        input_obj: dict[str, Any]
        if text is not None:
            if not text.strip():
                raise ValueError("text cannot be empty")
            input_obj = {"text": text.strip()}
        elif segments is not None:
            input_obj = {"segments": segments}
        else:
            input_obj = {"file_id": file_id}

        payload: dict[str, Any] = {
            "model": model,
            "input": input_obj,
            "avatar": avatar,
            "size": size,
            "background": background,
        }
        if background == "solid":
            payload["background_color"] = background_color

        raw = self._request_json("POST", "/sign/generations", payload=payload, idempotent=True)
        return self._parse_generation(raw, mode="live")

    def get_generation(self, generation_id: str) -> GenerationResult:
        if not self.is_live:
            return self.create_generation(text="Demo signing avatar replay")
        raw = self._request_json(
            "GET",
            f"/sign/generations/{urllib.parse.quote(generation_id, safe='')}",
        )
        return self._parse_generation(raw, mode="live")

    @staticmethod
    def _parse_generation(raw: dict[str, Any], mode: RunMode) -> GenerationResult:
        segments = SignSpeakClient.normalize_segments(raw.get("segments") or [], prefix="slg_seg")
        return GenerationResult(
            id=str(raw.get("id", "")),
            object=str(raw.get("object", "sign.generation")),
            model=str(raw.get("model", DEFAULT_SLG_MODEL)),
            status=raw.get("status", "queued"),
            avatar=str(raw.get("avatar", "")),
            size=str(raw.get("size", "720p")),
            background=raw.get("background", "original"),
            background_color=raw.get("background_color"),
            output=raw.get("output"),
            segments=segments,
            usage=raw.get("usage"),
            created_at=int(raw.get("created_at", 0)),
            completed_at=int(raw["completed_at"]) if raw.get("completed_at") is not None else None,
            mode=mode,
            notice=None if mode == "live" else DEMO_REPLAY_NOTICE,
        )

    # ------------------------------------------------------------------
    # Synchronous Text-to-Speech: POST /v1/audio/speech
    # ------------------------------------------------------------------
    def synthesize_speech(
        self,
        text: str,
        *,
        model: str = DEFAULT_TTS_MODEL,
        voice: Literal["default-female", "default-male"] = "default-female",
        language: str = "en",
    ) -> dict[str, Any]:
        clean = text.strip()
        if not clean:
            raise ValueError("Speech input text cannot be empty")
        if len(clean) > 4096:
            raise ValueError("Speech input exceeds Sign-Speak 4096 character limit")
        if not self.is_live:
            return {
                "mime_type": "audio/mpeg",
                "audio_base64": None,
                "voice": voice,
                "language": language,
                "characters": len(clean),
                "mode": "DEMO_REPLAY",
                "notice": DEMO_REPLAY_NOTICE,
            }
        payload = {
            "model": model,
            "input": clean,
            "voice": voice,
            "language": language,
        }
        _, headers, resp_body = self._request_raw(
            "POST",
            "/audio/speech",
            body=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "audio/mpeg, audio/wav, application/octet-stream"},
        )
        return {
            "mime_type": headers.get("content-type", "audio/mpeg"),
            "audio_base64": base64.b64encode(resp_body).decode("ascii"),
            "voice": voice,
            "language": language,
            "characters": len(clean),
            "mode": "live",
            "notice": None,
        }

    # ------------------------------------------------------------------
    # Human-in-the-Loop Feedback: POST /v1/feedback
    # ------------------------------------------------------------------
    def submit_feedback(
        self,
        *,
        segment_id: str,
        rating: Literal["good", "bad"],
        correction: str | None = None,
        comment: str | None = None,
    ) -> FeedbackResult:
        if rating not in ("good", "bad"):
            raise ValueError("rating must be 'good' or 'bad'")
        if not segment_id.strip():
            raise ValueError("segment_id is required")
        if comment and len(comment) > 2000:
            raise ValueError("comment exceeds 2000 character limit")

        if not self.is_live:
            return FeedbackResult(
                id=f"fb_demo_{uuid.uuid4().hex[:8]}",
                object="feedback",
                segment_id=segment_id,
                rating=rating,
                correction=correction,
                comment=comment,
                created_at=int(time.time()),
                mode="DEMO_REPLAY",
                notice=DEMO_REPLAY_NOTICE,
            )

        payload: dict[str, Any] = {"segment_id": segment_id, "rating": rating}
        if correction:
            payload["correction"] = correction.strip()
        if comment:
            payload["comment"] = comment.strip()
        raw = self._request_json("POST", "/feedback", payload=payload, idempotent=True)
        return FeedbackResult(
            id=str(raw.get("id", "")),
            object=str(raw.get("object", "feedback")),
            segment_id=str(raw.get("segment_id", segment_id)),
            rating=rating,
            correction=correction,
            comment=comment,
            created_at=int(raw.get("created_at", int(time.time()))),
            mode="live",
            notice=None,
        )

    # ------------------------------------------------------------------
    # Real-Time WebRTC Client Secret: POST /v1/realtime/client_secrets
    # ------------------------------------------------------------------
    def create_realtime_client_secret(
        self,
        *,
        final_model: str = "iris.5.glance",
        interim_model: str = "iris.5.glimpse",
        fps: Literal[15, 30] = 15,
        enable_sad: bool = False,
        expires_after_seconds: int = 60,
    ) -> dict[str, Any]:
        if final_model not in IRIS_MODELS or interim_model not in IRIS_MODELS:
            raise ValueError("Invalid IRIS model specified for realtime session")
        if enable_sad and final_model == "iris.5.glimpse":
            raise ValueError(
                "Sign Activity Detection requires final_model of iris.5.glance or higher"
            )
        session_cfg: dict[str, Any] = {
            "modalities": ["slr"],
            "slr": {
                "model": final_model,
                "fps": fps,
                "interim": {"model": interim_model, "rate_hz": 2},
            },
        }
        if enable_sad:
            session_cfg["slr"]["sign_activity_detection"] = {"enabled": True}

        if not self.is_live:
            now = int(time.time())
            return {
                "id": f"rtcs_demo_{uuid.uuid4().hex[:8]}",
                "object": "realtime.client_secret",
                "client_secret": {
                    "value": "s8k_cs_demo_replay_placeholder",
                    "expires_at": now + expires_after_seconds,
                },
                "session": session_cfg,
                "ice_servers": [{"urls": ["stun:stun.l.google.com:19302"]}],
                "mode": "DEMO_REPLAY",
                "notice": DEMO_REPLAY_NOTICE,
            }

        extra_headers = {"Sign-Speak-Beta": "sign-activity-detection"} if enable_sad else None
        raw = self._request_json(
            "POST",
            "/realtime/client_secrets",
            payload={
                "expires_after_seconds": expires_after_seconds,
                "session": session_cfg,
            },
            extra_headers=extra_headers,
            idempotent=True,
        )
        raw["mode"] = "live"
        raw["notice"] = None
        return raw

    # ------------------------------------------------------------------
    # Catalog & Usage: /v1/models, /v1/avatars, /v1/usage
    # ------------------------------------------------------------------
    def list_models(self) -> list[dict[str, Any]]:
        if not self.is_live:
            return [m.to_dict() for m in IRIS_MODELS.values()]
        raw = self._request_json("GET", "/models")
        return list(raw.get("data", []))

    def list_avatars(self) -> list[AvatarInfo]:
        if not self.is_live:
            return list(DEMO_AVATARS)
        raw = self._request_json("GET", "/avatars")
        return [
            AvatarInfo(
                id=str(item["id"]),
                name=str(item["name"]),
                object=str(item.get("object", "avatar")),
                preview_url=item.get("preview_url"),
                custom=bool(item.get("custom", False)),
            )
            for item in (raw.get("data") or [])
        ]

    def get_usage(self, start_time: str | int | float | None = None) -> UsageReport:
        """GET /v1/usage.

        The API requires ``start_time`` as Unix seconds (ISO-8601 is rejected with HTTP 400).
        Defaults to 30 days ago (UTC); ``start_time`` may be Unix seconds or a UTC ISO-8601 string.
        """
        if not self.is_live:
            return build_demo_usage()
        query = urllib.parse.urlencode({"start_time": str(_usage_start_time_unix(start_time))})
        raw = self._request_json("GET", f"/usage?{query}")
        quota = raw.get("quota") or {}
        input_q = quota.get("input_seconds") or {}
        rows = raw.get("data") or []
        total_sec = sum(float(r.get("input_seconds", 0.0)) for r in rows)
        total_credits = sum(float(r.get("credits", 0.0)) for r in rows)
        total_reqs = sum(int(r.get("requests", 0)) for r in rows)
        return UsageReport(
            object=str(raw.get("object", "usage_report")),
            input_seconds_used=round(total_sec, 2),
            input_seconds_limit=float(input_q.get("limit", 36000.0)),
            credits_used=round(total_credits, 4),
            credits_remaining=max(0.0, round(100.0 - total_credits, 4)),
            requests_count=total_reqs,
            mode="live",
            notice=None,
        )
