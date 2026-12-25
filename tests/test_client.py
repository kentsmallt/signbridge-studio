"""Unit tests for SignSpeakClient (live HTTP transport mocking + DEMO_REPLAY mode)."""

from __future__ import annotations

import json
import urllib.request
from typing import Any

import pytest

from signbridge.client import (
    DEFAULT_BASE_URL,
    SignSpeakAPIError,
    SignSpeakClient,
    build_multipart_file_upload,
)
from signbridge.models import DEMO_REPLAY_NOTICE


def test_multipart_purpose_strictly_precedes_file() -> None:
    body, content_type = build_multipart_file_upload(
        b"fake-mp4-bytes",
        filename="hello.mp4",
        mime_type="video/mp4",
        purpose="input",
        boundary="TESTBND",
    )
    assert content_type == "multipart/form-data; boundary=TESTBND"
    purpose_idx = body.index(b'name="purpose"')
    file_idx = body.index(b'name="file"')
    assert purpose_idx < file_idx
    assert b"fake-mp4-bytes" in body


def test_multipart_rejects_empty_bytes_and_bad_purpose() -> None:
    with pytest.raises(ValueError, match="empty"):
        build_multipart_file_upload(b"", filename="a.mp4")
    with pytest.raises(ValueError, match="Unsupported purpose"):
        build_multipart_file_upload(b"123", filename="a.mp4", purpose="invalid")  # type: ignore[arg-type]


def test_demo_replay_mode_default_when_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SIGN_SPEAK_API_KEY", raising=False)
    client = SignSpeakClient()
    assert not client.is_live
    assert client.mode == "DEMO_REPLAY"
    res = client.create_translation(scenario_id="product_standup", model="iris.5.glance")
    assert res.mode == "DEMO_REPLAY"
    assert res.notice == DEMO_REPLAY_NOTICE
    assert res.status == "completed"
    assert len(res.segments) == 6
    assert res.confidence == pytest.approx(0.91)


def test_live_translation_request_headers_and_payload() -> None:
    captured: list[urllib.request.Request] = []

    def fake_transport(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        captured.append(req)
        if req.get_method() == "POST" and req.full_url.endswith("/sign/translations"):
            return (
                202,
                {"location": f"{DEFAULT_BASE_URL}/sign/translations/slrtx_live_1"},
                json.dumps(
                    {
                        "id": "slrtx_live_1",
                        "object": "sign.translation",
                        "model": "iris.5.view",
                        "status": "queued",
                        "sign_language": "ase",
                        "language": "en",
                        "created_at": 1766620800,
                    }
                ).encode("utf-8"),
            )
        if req.get_method() == "GET" and req.full_url.endswith("/sign/translations/slrtx_live_1"):
            return (
                200,
                {},
                json.dumps(
                    {
                        "id": "slrtx_live_1",
                        "object": "sign.translation",
                        "model": "iris.5.view",
                        "status": "completed",
                        "sign_language": "ase",
                        "language": "en",
                        "text": "Hello world.",
                        "confidence": 0.88,
                        "segments": [{"id": "seg_1", "start": 0.0, "end": 2.4, "text": "Hello world."}],
                        "created_at": 1766620800,
                        "completed_at": 1766620803,
                    }
                ).encode("utf-8"),
            )
        raise AssertionError(f"Unexpected request: {req.get_method()} {req.full_url}")

    client = SignSpeakClient(api_key="s8k_sk_test_123", transport=fake_transport, sleep_fn=lambda _: None)
    assert client.is_live
    assert client.mode == "live"

    job = client.create_translation(
        model="iris.5.view",
        url="https://example.com/asl.mp4",
        hint="meeting standup",
        response_format="vtt",
    )
    assert job.status == "queued"
    assert job.id == "slrtx_live_1"

    req = captured[0]
    assert req.get_header("Authorization") == "Bearer s8k_sk_test_123"
    assert req.get_header("Idempotency-key") is not None
    sent = json.loads(req.data.decode("utf-8"))  # type: ignore[union-attr]
    assert sent == {
        "model": "iris.5.view",
        "input": {"url": "https://example.com/asl.mp4"},
        "response_format": "vtt",
        "hint": "meeting standup",
    }

    done = client.wait_for_translation(job.id, poll_interval=0.01)
    assert done.status == "completed"
    assert done.mode == "live"
    assert done.notice is None
    assert done.segments[0].text == "Hello world."


def test_live_client_retries_429_respecting_retry_after() -> None:
    calls = 0
    sleeps: list[float] = []

    def fake_transport(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return (
                429,
                {"retry-after": "0.25"},
                json.dumps({"error": {"type": "rate_limit_error", "code": "rate_limited", "message": "Slow down"}}).encode(),
            )
        return (200, {}, json.dumps({"object": "list", "data": [{"id": "iris.5.glance"}]}).encode())

    client = SignSpeakClient(api_key="s8k_sk_test", transport=fake_transport, sleep_fn=sleeps.append)
    models = client.list_models()
    assert calls == 2
    assert sleeps == [0.25]
    assert models == [{"id": "iris.5.glance"}]


def test_live_client_parses_structured_api_error() -> None:
    def fake_transport(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        return (
            401,
            {},
            json.dumps(
                {
                    "error": {
                        "type": "authentication_error",
                        "code": "invalid_api_key",
                        "message": "Invalid key",
                        "param": None,
                    }
                }
            ).encode(),
        )

    client = SignSpeakClient(api_key="s8k_sk_bad", transport=fake_transport)
    with pytest.raises(SignSpeakAPIError) as exc_info:
        client.list_models()
    assert exc_info.value.status_code == 401
    assert exc_info.value.code == "invalid_api_key"
    assert exc_info.value.error_type == "authentication_error"


def test_live_validation_rules() -> None:
    client = SignSpeakClient(api_key="s8k_sk_test", transport=lambda r, t: (200, {}, b"{}"))
    with pytest.raises(ValueError, match="Unsupported SLR model"):
        client.create_translation(model="iris.99.fake", url="https://example.com/a.mp4")
    with pytest.raises(ValueError, match="https://"):
        client.create_translation(model="iris.5.glance", url="http://insecure.example.com/a.mp4")
    with pytest.raises(ValueError, match="Provide exactly one"):
        client.create_translation(model="iris.5.glance")
    with pytest.raises(ValueError, match="Sign Activity Detection requires"):
        client.create_realtime_client_secret(final_model="iris.5.glimpse", enable_sad=True)


def test_live_generation_feedback_speech_and_realtime_headers() -> None:
    seen: list[tuple[str, str, dict[str, Any], str | None]] = []

    def fake_transport(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        seen.append((req.get_method(), req.full_url, body, req.get_header("Sign-speak-beta")))
        if req.full_url.endswith("/sign/generations"):
            return (
                202,
                {},
                json.dumps(
                    {
                        "id": "slggen_1",
                        "object": "sign.generation",
                        "model": "slg.1.md",
                        "status": "completed",
                        "avatar": "avatar_maya_720p",
                        "size": "720p",
                        "background": "solid",
                        "background_color": "#0B1220",
                        "segments": [{"id": "s1", "start": 0.0, "end": 3.0, "text": "Hello"}],
                        "created_at": 1766620800,
                    }
                ).encode(),
            )
        if req.full_url.endswith("/feedback"):
            return (
                201,
                {},
                json.dumps({"id": "fb_1", "object": "feedback", "segment_id": "seg_1", "created_at": 1766620801}).encode(),
            )
        if req.full_url.endswith("/audio/speech"):
            return (200, {"content-type": "audio/mpeg"}, b"ID3-fake-audio")
        if req.full_url.endswith("/realtime/client_secrets"):
            return (
                201,
                {},
                json.dumps(
                    {
                        "id": "rtcs_1",
                        "object": "realtime.client_secret",
                        "client_secret": {"value": "s8k_cs_xyz", "expires_at": 1766620900},
                        "session": body["session"],
                        "ice_servers": [],
                    }
                ).encode(),
            )
        raise AssertionError(req.full_url)

    client = SignSpeakClient(api_key="s8k_sk_live", transport=fake_transport)
    gen = client.create_generation(text="Hello", avatar="avatar_maya_720p", background="solid", background_color="#0B1220")
    assert gen.id == "slggen_1"
    assert gen.background_color == "#0B1220"

    fb = client.submit_feedback(segment_id="seg_1", rating="bad", correction="Hello world")
    assert fb.id == "fb_1"
    assert fb.mode == "live"

    tts = client.synthesize_speech("Hello team", voice="default-male")
    assert tts["mime_type"] == "audio/mpeg"
    assert tts["audio_base64"] is not None

    rt = client.create_realtime_client_secret(final_model="iris.5.glance", interim_model="iris.5.glimpse", enable_sad=True)
    assert rt["client_secret"]["value"] == "s8k_cs_xyz"
    assert seen[-1][3] == "sign-activity-detection"


def test_get_usage_sends_default_start_time_30_days_ago(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live GET /v1/usage must include start_time (API returns 400 without it)."""
    import datetime as dt
    import urllib.parse

    seen: list[str] = []

    def fake_transport(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        seen.append(req.full_url)
        body = {
            "object": "usage_report",
            "data": [{"input_seconds": 72.553, "credits": 0.505, "requests": 3}],
            "quota": {"input_seconds": {"limit_seconds": 36000.0, "used_seconds": 72.553}, "period": "rolling_30d"},
        }
        return 200, {"content-type": "application/json"}, json.dumps(body).encode()

    monkeypatch.delenv("SIGN_SPEAK_API_KEY", raising=False)
    client = SignSpeakClient(api_key="s8k_sk_" + "x" * 24, transport=fake_transport)
    before = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)
    report = client.get_usage()
    after = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)

    assert len(seen) == 1
    parts = urllib.parse.urlsplit(seen[0])
    assert parts.path == "/v1/usage"
    params = urllib.parse.parse_qs(parts.query)
    assert "start_time" in params and len(params["start_time"]) == 1
    value = params["start_time"][0]
    assert value.isdigit(), "live API requires Unix seconds"
    parsed = dt.datetime.fromtimestamp(int(value), tz=dt.timezone.utc)
    assert before - dt.timedelta(seconds=5) <= parsed <= after + dt.timedelta(seconds=5)
    assert report.mode == "live"
    assert report.requests_count == 3
    assert report.input_seconds_used == pytest.approx(72.55)


def test_get_usage_accepts_explicit_start_time(monkeypatch: pytest.MonkeyPatch) -> None:
    import datetime as dt
    import urllib.parse

    seen: list[str] = []

    def fake_transport(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        seen.append(req.full_url)
        return 200, {"content-type": "application/json"}, json.dumps({"object": "usage_report", "data": []}).encode()

    monkeypatch.delenv("SIGN_SPEAK_API_KEY", raising=False)
    client = SignSpeakClient(api_key="s8k_sk_" + "x" * 24, transport=fake_transport)
    client.get_usage(start_time="2026-12-01T00:00:00Z")
    params = urllib.parse.parse_qs(urllib.parse.urlsplit(seen[0]).query)
    # ISO-8601 input is converted to Unix seconds, which the live API requires.
    assert params["start_time"] == [str(int(dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc).timestamp()))]
    client.get_usage(start_time=1795588740)
    params = urllib.parse.parse_qs(urllib.parse.urlsplit(seen[1]).query)
    assert params["start_time"] == ["1795588740"]
