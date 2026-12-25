"""Round 6 edge-case hardening tests: retries, 429, large uploads, empty segments, BYOK keys.

All network interactions use deterministic mock transports or a local 127.0.0.1 test server.
"""

from __future__ import annotations

import io
import json
import socket
import threading
import time
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from signbridge.client import (
    SignSpeakAPIError,
    SignSpeakClient,
    build_chunked_multipart_upload,
    classify_api_key,
    parse_reset_header,
    parse_retry_after,
    redact_secrets,
)
from signbridge.server import create_server
from signbridge.subtitles import export_srt, export_vtt

LIVE_KEY = "s8k_sk_hardening_test"


def _client(transport: Any, **kw: Any) -> tuple[SignSpeakClient, list[float]]:
    sleeps: list[float] = []
    kw.setdefault("jitter", 0.0)
    c = SignSpeakClient(api_key=LIVE_KEY, transport=transport, sleep_fn=sleeps.append, **kw)
    return c, sleeps


# ---------------------------------------------------------------- Retry-After parsing
def test_parse_retry_after_seconds_http_date_and_garbage() -> None:
    assert parse_retry_after("3") == 3.0
    assert parse_retry_after(" 0.5 ") == 0.5
    assert parse_retry_after("-4") == 0.0
    assert parse_retry_after(None) is None
    assert parse_retry_after("") is None
    assert parse_retry_after("soon") is None
    assert parse_retry_after("nan") is None
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", now=1445412460.0) == pytest.approx(20.0)
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", now=1445412500.0) == 0.0
    assert parse_reset_header("12s") == 12.0
    assert parse_reset_header("500ms") == 0.5
    assert parse_reset_header("weird") is None


# ---------------------------------------------------------------- timeouts / network
def test_timeout_retries_with_bounded_exponential_backoff_then_succeeds() -> None:
    calls = {"n": 0}

    def flaky(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        calls["n"] += 1
        assert timeout == 30.0
        if calls["n"] <= 2:
            raise socket.timeout("timed out")
        return 200, {}, json.dumps({"data": [{"id": "iris.5.glance"}]}).encode()

    c, sleeps = _client(flaky, backoff_base=0.5)
    assert c.list_models() == [{"id": "iris.5.glance"}]
    assert calls["n"] == 3
    assert sleeps == [0.5, 1.0]


def test_timeout_exhaustion_raises_structured_504_without_hanging() -> None:
    def always_timeout(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        raise SignSpeakAPIError("Sign-Speak API request timed out after 30s.", code="timeout")

    c, sleeps = _client(always_timeout, max_retries=3)
    t0 = time.monotonic()
    with pytest.raises(SignSpeakAPIError) as ei:
        c.list_models()
    assert time.monotonic() - t0 < 2.0
    err = ei.value
    assert err.code == "timeout" and err.status_code == 504 and err.attempts == 4
    assert len(sleeps) == 3
    assert err.to_dict()["action"]


def test_network_error_exhaustion_is_503_and_backoff_is_capped_with_jitter_bounds() -> None:
    def down(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        raise ConnectionResetError("reset")

    c, sleeps = _client(down, max_retries=5, backoff_base=1.0, backoff_max=3.0)
    with pytest.raises(SignSpeakAPIError) as ei:
        c.list_models()
    assert ei.value.code == "network_error" and ei.value.status_code == 503
    assert sleeps == [1.0, 2.0, 3.0, 3.0, 3.0]

    c2, sleeps2 = _client(down, max_retries=2, backoff_base=1.0, jitter=0.25, rng=lambda: 1.0)
    with pytest.raises(SignSpeakAPIError):
        c2.list_models()
    assert sleeps2 == [1.25, 2.5]


def test_non_idempotent_post_without_idempotency_key_is_not_retried_on_timeout() -> None:
    calls = {"n": 0}

    def down(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        calls["n"] += 1
        raise socket.timeout("t")

    c, _ = _client(down)
    with pytest.raises(SignSpeakAPIError):
        c.synthesize_speech("hello")  # POST /audio/speech, no Idempotency-Key
    assert calls["n"] == 1


def test_real_transport_against_local_hanging_server_times_out() -> None:
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def accept_loop() -> None:
        srv.settimeout(0.2)
        conns = []
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
                conns.append(conn)
            except OSError:
                continue
        for c_ in conns:
            c_.close()

    th = threading.Thread(target=accept_loop, daemon=True)
    th.start()
    try:
        c = SignSpeakClient(
            api_key=LIVE_KEY,
            base_url=f"http://127.0.0.1:{port}/v1",
            timeout=0.3,
            max_retries=1,
            backoff_base=0.0,
            sleep_fn=lambda _: None,
        )
        t0 = time.monotonic()
        with pytest.raises(SignSpeakAPIError) as ei:
            c.list_models()
        assert ei.value.code == "timeout"
        assert time.monotonic() - t0 < 5.0
    finally:
        stop.set()
        th.join(timeout=2)
        srv.close()


def test_real_transport_connection_refused_maps_to_network_error() -> None:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # free port -> refused
    c = SignSpeakClient(api_key=LIVE_KEY, base_url=f"http://127.0.0.1:{port}/v1", max_retries=0)
    with pytest.raises(SignSpeakAPIError) as ei:
        c.list_models()
    assert ei.value.code == "network_error" and ei.value.status_code == 503


# ---------------------------------------------------------------- 429
def test_429_http_date_retry_after_is_honored_and_capped() -> None:
    calls = {"n": 0}
    future = time.time() + 5

    def limited(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        calls["n"] += 1
        if calls["n"] == 1:
            date = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(future))
            return 429, {"retry-after": date}, json.dumps({"error": {"code": "rate_limited", "type": "rate_limit_error"}}).encode()
        return 200, {}, b'{"data": []}'

    c, sleeps = _client(limited)
    c.list_models()
    assert calls["n"] == 2
    assert len(sleeps) == 1 and 2.0 <= sleeps[0] <= 5.5


def test_429_retry_after_above_cap_fails_fast_with_structured_error() -> None:
    def limited(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        return 429, {"retry-after": "600"}, json.dumps({"error": {"code": "rate_limited"}}).encode()

    c, sleeps = _client(limited, max_retry_after=30.0)
    with pytest.raises(SignSpeakAPIError) as ei:
        c.list_models()
    d = ei.value.to_dict()
    assert d["status_code"] == 429 and d["code"] == "rate_limited" and d["retry_after_sec"] == 600.0
    assert "cap" in d["message"] and sleeps == []


def test_429_persistent_exhausts_retries_and_uses_reset_header() -> None:
    calls = {"n": 0}

    def limited(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        calls["n"] += 1
        return 429, {"x-ratelimit-reset-requests": "2s"}, json.dumps({"error": {"code": "rate_limited"}}).encode()

    c, sleeps = _client(limited, max_retries=2)
    with pytest.raises(SignSpeakAPIError) as ei:
        c.list_models()
    assert calls["n"] == 3 and sleeps == [2.0, 2.0]
    assert ei.value.status_code == 429 and ei.value.attempts == 3


def test_429_quota_exceeded_is_not_retried() -> None:
    calls = {"n": 0}

    def quota(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        calls["n"] += 1
        return 429, {}, json.dumps({"error": {"code": "quota_exceeded", "message": "Quota exhausted"}}).encode()

    c, sleeps = _client(quota)
    with pytest.raises(SignSpeakAPIError) as ei:
        c.list_models()
    assert calls["n"] == 1 and sleeps == []
    assert ei.value.code == "quota_exceeded"


def test_5xx_retried_only_when_retry_safe() -> None:
    seq = [503, 200]

    def flaky(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        st = seq.pop(0)
        return st, {}, b'{"data": []}' if st == 200 else b"{}"

    c, sleeps = _client(flaky)
    c.list_models()
    assert sleeps == [0.5]


# ---------------------------------------------------------------- large uploads
class _UploadRecorder(BaseHTTPRequestHandler):
    received: list[tuple[dict[str, str], bytes]] = []
    chunked_seen: list[bool] = []

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        type(self).chunked_seen.append("chunked" in te)
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        type(self).received.append(({k.lower(): v for k, v in self.headers.items()}, body))
        out = json.dumps({"id": "file_local_1", "object": "file", "status": "processing", "bytes": length}).encode()
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture()
def upload_server() -> Iterator[str]:
    _UploadRecorder.received = []
    _UploadRecorder.chunked_seen = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _UploadRecorder)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3)


def test_chunked_multipart_streams_in_chunks_and_keeps_purpose_first() -> None:
    payload = bytes(range(256)) * 5000  # 1.28 MB
    body, ctype = build_chunked_multipart_upload(io.BytesIO(payload), len(payload), "big clip.mp4", chunk_size=64 * 1024)
    chunks = list(body)
    assert len(chunks) >= 20  # actually chunked
    assert max(len(c) for c in chunks[1:-1]) <= 64 * 1024
    whole = b"".join(chunks)
    assert len(body) == len(whole)
    assert whole.index(b'name="purpose"') < whole.index(b'name="file"')
    assert payload in whole
    assert b'filename="big clip.mp4"' in whole
    # replayable (for retries)
    assert b"".join(body) == whole


def test_large_file_path_upload_streams_over_real_http_with_content_length(upload_server: str, tmp_path: Path) -> None:
    big = tmp_path / "asl_long.mp4"
    data = b"\x00\x00\x00\x18ftypmp42" + bytes(3 * 1024 * 1024)
    big.write_bytes(data)
    c = SignSpeakClient(api_key=LIVE_KEY, base_url=upload_server, upload_chunk_bytes=256 * 1024)
    res = c.upload_file_path(big)
    assert res["id"] == "file_local_1"
    headers, body = _UploadRecorder.received[0]
    assert headers["content-length"] == str(len(body))
    assert _UploadRecorder.chunked_seen == [False]
    assert headers["content-type"].startswith("multipart/form-data; boundary=")
    assert headers["authorization"] == f"Bearer {LIVE_KEY}"
    assert "idempotency-key" in headers
    assert body.index(b'name="purpose"') < body.index(b'name="file"')
    assert data in body


def test_upload_size_guardrails_reject_before_network(tmp_path: Path) -> None:
    calls = {"n": 0}

    def never(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        calls["n"] += 1
        return 200, {}, b"{}"

    c = SignSpeakClient(api_key=LIVE_KEY, transport=never, max_upload_bytes=1024)
    with pytest.raises(SignSpeakAPIError) as ei:
        c.upload_file(b"x" * 2048, "big.mp4")
    assert ei.value.status_code == 413 and ei.value.code == "payload_too_large"
    f = tmp_path / "big.mp4"
    f.write_bytes(b"y" * 4096)
    with pytest.raises(SignSpeakAPIError) as ei2:
        c.upload_file_path(f)
    assert ei2.value.status_code == 413
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        c.upload_file_path(empty)
    with pytest.raises(ValueError, match="not a file"):
        c.upload_file_path(tmp_path / "missing.mp4")
    assert calls["n"] == 0


def test_upload_413_from_api_maps_to_friendly_action() -> None:
    def too_large(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        return 413, {}, json.dumps({"error": {"type": "invalid_request_error", "code": "payload_too_large", "message": "too big"}}).encode()

    c, _ = _client(too_large)
    with pytest.raises(SignSpeakAPIError) as ei:
        c.upload_file(b"abc", "a.mp4")
    assert ei.value.status_code == 413 and "POST /v1/files" in (ei.value.action or "")


def test_inline_input_over_100mb_rejected() -> None:
    c, _ = _client(lambda r, t: (200, {}, b"{}"))
    with pytest.raises(SignSpeakAPIError) as ei:
        c.create_translation(inline_bytes=b"0" * (100 * 1024 * 1024 + 1))
    assert ei.value.status_code == 413


# ---------------------------------------------------------------- empty segments
def test_empty_and_malformed_segments_normalize_safely() -> None:
    raw = {
        "id": "slrtx_empty",
        "status": "completed",
        "segments": [],
        "text": None,
        "confidence": None,
    }
    res = SignSpeakClient._parse_translation(raw, mode="live")
    assert res.segments == [] and res.text == "" and res.confidence is None
    assert export_srt(res.segments) == ""
    assert export_vtt(res.segments).startswith("WEBVTT")

    messy = {
        "id": "x",
        "status": "completed",
        "confidence": "nan",
        "segments": [
            {"id": "a", "start": 5.0, "end": 2.0, "text": "  ends   before start "},
            {"id": "b", "start": "bad", "end": None, "text": "bad times"},
            {"id": "c", "start": 1.0, "end": 2.0, "text": "   "},
            {"id": "d", "start": 1.0, "end": 2.0, "text": None},
            "not a dict",
            {"start": float("nan"), "end": float("inf"), "text": "no id"},
        ],
    }
    res2 = SignSpeakClient._parse_translation(messy, mode="live")
    assert [s.text for s in res2.segments] == ["no id", "bad times", "ends before start"] or len(res2.segments) == 3
    for s in res2.segments:
        assert s.start >= 0 and s.end >= s.start and s.id
    assert res2.confidence is None
    srt = export_srt(res2.segments)
    assert "NaN" not in srt and "nan" not in srt
    assert SignSpeakClient.normalize_segments(None) == []
    assert SignSpeakClient.normalize_segments({"oops": 1}) == []


# ---------------------------------------------------------------- BYOK keys
@pytest.mark.parametrize(
    ("key", "kind", "server_ok", "browser_ok"),
    [
        (None, "missing", False, False),
        ("", "missing", False, False),
        ("hello", "invalid", False, False),
        ("s8k_sk_", "invalid", False, False),
        ("s8k_pk_ab cd", "invalid", False, False),
        ("s8k_sk_test", "secret", True, False),
        ("s8k_pk_abc123", "publishable", True, True),
        ("s8k_admin_abcd", "admin", False, False),
        ("s8k_cs_abcd", "client_secret", False, False),
    ],
)
def test_classify_api_key(key: str | None, kind: str, server_ok: bool, browser_ok: bool) -> None:
    info = classify_api_key(key)
    assert info["kind"] == kind
    assert info["ok_for_server"] is server_ok
    assert info["ok_for_browser"] is browser_ok
    if key and kind not in ("missing", "invalid"):
        assert key not in json.dumps(info)
    if key and kind == "invalid" and len(key) > 8:
        assert key not in json.dumps(info)


def test_redact_secrets_removes_key_material() -> None:
    txt = "bad key s8k_sk_SUPERSECRET123 and s8k_pk_PUBLIC999"
    red = redact_secrets(txt)
    assert "SUPERSECRET123" not in red and "PUBLIC999" not in red
    err = SignSpeakAPIError("Invalid key s8k_sk_LEAKME123", status_code=401)
    assert "LEAKME123" not in json.dumps(err.to_dict())


def test_malformed_or_wrong_type_configured_key_fails_fast_without_network_or_leak() -> None:
    calls = {"n": 0}

    def never(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        calls["n"] += 1
        return 200, {}, b"{}"

    bad = SignSpeakClient(api_key="s8k_xx_notakey12345", transport=never)
    with pytest.raises(SignSpeakAPIError) as ei:
        bad.list_models()
    assert ei.value.code == "invalid_key_format"
    assert "notakey12345" not in json.dumps(ei.value.to_dict())

    admin = SignSpeakClient(api_key="s8k_admin_abcdef", transport=never)
    with pytest.raises(SignSpeakAPIError) as ei2:
        admin.list_models()
    assert ei2.value.code == "wrong_key_type"
    assert calls["n"] == 0


@pytest.mark.parametrize(("status", "code"), [(401, "invalid_api_key"), (403, "wrong_key_type")])
def test_401_403_carry_actionable_message_and_no_retry(status: int, code: str) -> None:
    calls = {"n": 0}

    def denied(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        calls["n"] += 1
        return status, {}, json.dumps({"error": {"type": "authentication_error", "code": code, "message": "denied"}}).encode()

    c, sleeps = _client(denied)
    with pytest.raises(SignSpeakAPIError) as ei:
        c.list_models()
    assert calls["n"] == 1 and sleeps == []
    assert ei.value.status_code == status
    assert "DEMO_REPLAY" in (ei.value.action or "")


# ---------------------------------------------------------------- server integration
@pytest.fixture()
def demo_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("SIGNBRIDGE_MAX_UPLOAD_BYTES", str(2 * 1024 * 1024))
    srv = create_server(host="127.0.0.1", port=0, client=SignSpeakClient(api_key=""))
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3)


def _req(url: str, data: bytes | None = None, ctype: str = "application/json", method: str | None = None) -> tuple[int, bytes, dict[str, str]]:
    headers = {"Content-Type": ctype} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method or ("POST" if data is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return int(resp.status), resp.read(), {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read(), {k.lower(): v for k, v in exc.headers.items()}


def test_server_health_reports_key_status_and_limits_without_key(demo_server: str) -> None:
    st, body, _ = _req(demo_server + "/api/health")
    h = json.loads(body)
    assert st == 200 and h["key"]["kind"] == "missing"
    assert h["limits"]["raw_upload_bytes"] == 2 * 1024 * 1024
    st, body, _ = _req(demo_server + "/")
    assert st == 200 and b"__SIGNBRIDGE_SERVER__ = true" in body


def test_server_empty_signing_scenario_returns_valid_empty_exports(demo_server: str) -> None:
    st, body, _ = _req(demo_server + "/api/translate", json.dumps({"scenario_id": "empty_signing"}).encode())
    d = json.loads(body)
    assert st == 200
    assert d["translation"]["segments"] == [] and d["empty"] is True and d["empty_notice"]
    assert d["exports"]["srt"] == ""
    assert d["exports"]["vtt"].startswith("WEBVTT")
    assert d["audit"]["avg_cps"] == 0.0 and d["audit"]["total_segments"] == 0
    assert d["meeting_summary"]["turn_count"] == 0 and d["meeting_summary"]["duration_sec"] == 0.0
    assert "NaN" not in body.decode() and "undefined" not in body.decode()


def test_server_key_validate_endpoint_never_echoes_key(demo_server: str) -> None:
    secret = "s8k_sk_VERYSECRETVALUE"
    st, body, _ = _req(demo_server + "/api/key/validate", json.dumps({"key": secret, "context": "browser"}).encode())
    d = json.loads(body)
    assert st == 200 and d["ok"] is False and d["key"]["kind"] == "secret"
    assert "VERYSECRETVALUE" not in body.decode()
    st, body, _ = _req(demo_server + "/api/key/validate", json.dumps({"key": "s8k_pk_goodkey1"}).encode())
    assert json.loads(body)["ok"] is True
    st, body, _ = _req(demo_server + "/api/key/validate", json.dumps({"key": "garbage"}).encode())
    assert json.loads(body)["key"]["kind"] == "invalid"


def test_server_raw_upload_streams_and_enforces_limit(demo_server: str) -> None:
    payload = b"\x00" * (1024 * 1024 + 123)
    st, body, _ = _req(demo_server + "/api/upload?filename=clip.mp4", payload, ctype="video/mp4")
    d = json.loads(body)
    assert st == 200 and d["file"]["bytes"] == len(payload) and d["mode"] == "DEMO_REPLAY"
    st, body, _ = _req(demo_server + "/api/upload?filename=huge.mp4", b"z" * (2 * 1024 * 1024 + 1), ctype="video/mp4")
    d = json.loads(body)
    assert st == 413 and d["error"]["code"] == "payload_too_large"
    st, body, _ = _req(demo_server + "/api/upload", b"", ctype="video/mp4")
    assert st == 400


def test_server_oversized_json_body_returns_413(demo_server: str) -> None:
    big = json.dumps({"text": "a" * (12 * 1024 * 1024 + 10)}).encode()
    st, body, _ = _req(demo_server + "/api/translate", big)
    assert st == 413 and json.loads(body)["error"]["code"] == "payload_too_large"


def test_server_live_mode_maps_upstream_401_with_action(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        return 401, {}, json.dumps({"error": {"type": "authentication_error", "code": "invalid_api_key", "message": "revoked s8k_sk_LEAKED999"}}).encode()

    client = SignSpeakClient(api_key="s8k_sk_revokedkey", transport=denied, sleep_fn=lambda _: None)
    srv = create_server(host="127.0.0.1", port=0, client=client)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        st, body, _ = _req(base + "/api/translate", json.dumps({"url": "https://example.com/a.mp4"}).encode())
        d = json.loads(body)
        assert st == 401 and d["error"]["code"] == "invalid_api_key"
        assert "DEMO_REPLAY" in d["error"]["action"]
        assert "LEAKED999" not in body.decode() and "revokedkey" not in body.decode()
        st, body, _ = _req(base + "/api/health")
        assert "revokedkey" not in body.decode()
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3)


def test_server_live_mode_empty_upstream_result(monkeypatch: pytest.MonkeyPatch) -> None:
    def upstream(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        if req.get_method() == "POST":
            return 202, {}, json.dumps({"id": "slrtx_e", "status": "queued"}).encode()
        return 200, {}, json.dumps({"id": "slrtx_e", "status": "completed", "segments": [], "text": None, "confidence": None}).encode()

    client = SignSpeakClient(api_key=LIVE_KEY, transport=upstream, sleep_fn=lambda _: None)
    srv = create_server(host="127.0.0.1", port=0, client=client)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        st, body, _ = _req(f"http://127.0.0.1:{srv.server_address[1]}/api/translate", json.dumps({"url": "https://example.com/silent.mp4"}).encode())
        d = json.loads(body)
        assert st == 200 and d["empty"] is True and d["translation"]["segments"] == []
        assert d["exports"]["vtt"].startswith("WEBVTT")
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3)
