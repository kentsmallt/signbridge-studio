"""End-to-end integration tests for SignBridge Studio HTTP server."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest

from signbridge.client import SignSpeakClient
from signbridge.server import create_server


@pytest.fixture()
def live_test_server() -> Iterator[str]:
    client = SignSpeakClient(api_key="")  # Deterministic DEMO_REPLAY mode
    srv = create_server(host="127.0.0.1", port=0, client=client)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def _http_json(url: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return int(exc.code), json.loads(exc.read().decode("utf-8"))


def test_health_static_index_and_catalog_endpoints(live_test_server: str) -> None:
    status, health = _http_json(f"{live_test_server}/api/health")
    assert status == 200
    assert health["ok"] is True
    assert health["mode"] == "DEMO_REPLAY"
    assert "DEMO_REPLAY" in health["notice"]

    with urllib.request.urlopen(f"{live_test_server}/", timeout=5) as resp:
        html = resp.read().decode("utf-8")
        assert resp.status == 200
        assert "SignBridge Studio" in html

    s_code, scenarios = _http_json(f"{live_test_server}/api/scenarios")
    assert s_code == 200
    assert len(scenarios["scenarios"]) == 3

    m_code, models = _http_json(f"{live_test_server}/api/models")
    assert m_code == 200
    assert len(models["iris_benchmarks"]) == 5

    a_code, avatars = _http_json(f"{live_test_server}/api/avatars")
    assert a_code == 200
    assert len(avatars["avatars"]) == 3

    u_code, usage = _http_json(f"{live_test_server}/api/usage")
    assert u_code == 200
    assert usage["credits_remaining"] == pytest.approx(98.66)


def test_translate_generate_feedback_realtime_and_export_endpoints(live_test_server: str) -> None:
    code, tr = _http_json(
        f"{live_test_server}/api/translate",
        {"scenario_id": "medical_intake", "model": "iris.5.view"},
    )
    assert code == 200
    assert tr["translation"]["mode"] == "DEMO_REPLAY"
    assert tr["translation"]["model"] == "iris.5.view"
    assert tr["audit"]["needs_review"] is True  # medical_intake confidence is 0.72 < 0.75
    assert "WEBVTT" in tr["exports"]["vtt"]
    assert "-->" in tr["exports"]["srt"]

    g_code, gen = _http_json(
        f"{live_test_server}/api/generate",
        {"text": "Your follow-up is confirmed.", "avatar": "avatar_alex_720p", "background": "solid", "background_color": "#0B1220"},
    )
    assert g_code == 200
    assert gen["generation"]["status"] == "completed"
    assert gen["generation"]["avatar"] == "avatar_alex_720p"

    sp_code, sp = _http_json(f"{live_test_server}/api/speech", {"text": "Hello from ASL signer.", "voice": "default-female"})
    assert sp_code == 200
    assert sp["mode"] == "DEMO_REPLAY"

    fb_code, fb = _http_json(
        f"{live_test_server}/api/feedback",
        {"segment_id": "seg_med_02", "rating": "bad", "correction": "Mild dizziness in the evening."},
    )
    assert fb_code == 201
    assert fb["feedback"]["segment_id"] == "seg_med_02"

    rt_code, rt = _http_json(
        f"{live_test_server}/api/realtime/session",
        {"final_model": "iris.5.glance", "interim_model": "iris.5.glimpse", "fps": 15, "enable_sad": True},
    )
    assert rt_code == 201
    assert rt["client_secret"]["value"].startswith("s8k_cs_")

    # Export .vtt binary download
    req = urllib.request.Request(
        f"{live_test_server}/api/export",
        data=json.dumps({"format": "vtt", "segments": tr["translation"]["segments"]}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert resp.status == 200
        assert "text/vtt" in resp.headers.get("Content-Type", "")
        assert resp.read().decode("utf-8").startswith("WEBVTT")


def test_server_input_validation_returns_400(live_test_server: str) -> None:
    code, err = _http_json(f"{live_test_server}/api/translate", {"model": "nonexistent.model"})
    assert code == 400
    assert err["error"]["code"] == "invalid_request"

    code2, _ = _http_json(f"{live_test_server}/api/export", {"format": "exe", "segments": []})
    assert code2 == 400

    code3, _ = _http_json(f"{live_test_server}/api/unknown", {})
    assert code3 == 404
