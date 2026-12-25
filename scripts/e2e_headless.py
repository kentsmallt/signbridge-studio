#!/usr/bin/env python3
"""Headless Chrome CDP end-to-end verification for SignBridge Studio.

Starts the local SignBridge server (DEMO_REPLAY by default), drives the UI through all
3 tabs, subtitle export (SRT/VTT downloads), signing avatar generation, meeting summary,
Deaf-in-the-loop feedback, empty-caption edge case, file-size guard and BYOK invalid-key
banner + fallback, and asserts 0 console errors, 0 page errors, 0 failed/HTTP-error requests.

Usage:
  PYTHONPATH=src python3 scripts/e2e_headless.py [--report artifacts/e2e_report.json]
Exit code 0 = all checks passed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from cdp_driver import HeadlessChrome  # noqa: E402
from signbridge.client import SignSpeakClient  # noqa: E402
from signbridge.server import create_server  # noqa: E402


class Checks:
    def __init__(self) -> None:
        self.results: list[dict[str, object]] = []

    def check(self, name: str, ok: object, detail: object = "") -> None:
        self.results.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail not in ("", None) else ""))

    @property
    def failed(self) -> list[dict[str, object]]:
        return [r for r in self.results if not r["ok"]]


def visible_text_has_bad_tokens(ch: HeadlessChrome) -> str:
    return str(
        ch.evaluate(
            "(() => { const t = document.body.innerText; const m = t.match(/\\b(undefined|NaN|Infinity|\\[object Object\\])\\b/g);"
            " return m ? m.join(',') : ''; })()"
        )
    )


def run(report_path: Path | None, screenshot_dir: Path | None) -> int:
    client = SignSpeakClient(api_key=os.environ.get("SIGNBRIDGE_E2E_SERVER_KEY", ""))
    srv = create_server(host="127.0.0.1", port=0, client=client)
    port = int(srv.server_address[1])
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    checks = Checks()
    dl = Path(tempfile.mkdtemp(prefix="signbridge_e2e_dl_"))
    summary: dict[str, object] = {}
    try:
        with urllib.request.urlopen(base + "/api/health", timeout=5) as r:
            health = json.loads(r.read().decode())
        print(f"SignBridge server at {base} (mode={health['mode']})")
        with HeadlessChrome(1440, 1000, download_dir=dl) as ch:
            ch.navigate(base + "/", wait=1.2)
            checks.check("page loads with server marker", ch.evaluate("window.__SIGNBRIDGE_SERVER__ === true"))
            ch.wait_for("document.querySelectorAll('#segmentList .segment-item').length > 0")

            # ---- Tabs
            for tab, panel in (("tab-subtitles", "panel-subtitles"), ("tab-meeting", "panel-meeting"), ("tab-realtime", "panel-realtime")):
                ch.click("#" + tab)
                ch.pump(0.3)
                active = ch.evaluate(
                    "document.getElementById(%s).classList.contains('active') && document.getElementById(%s).getAttribute('aria-selected') === 'true'"
                    % (json.dumps(panel), json.dumps(tab))
                )
                checks.check(f"tab {tab} activates {panel}", active)
            ch.click("#tab-subtitles")

            # ---- DEMO_REPLAY translation via local server
            ch.set_value("#scenarioSelect", "product_standup")
            ch.click("#btnRunTranslate")
            ch.wait_for("document.getElementById('translateStatus').textContent.includes('translation loaded')")
            n_segs = ch.evaluate("document.querySelectorAll('#segmentList .segment-item').length")
            status = ch.text("#translateStatus")
            checks.check("DEMO_REPLAY translation renders segments", n_segs == 6, f"{n_segs} segments; {status}")
            checks.check("status reports DEMO_REPLAY", "DEMO_REPLAY" in status, status)

            # medical scenario low-confidence flag
            ch.set_value("#scenarioSelect", "medical_intake")
            ch.click("#btnRunTranslate")
            ch.wait_for("document.getElementById('translateStatus').textContent.includes('medical_intake')")
            checks.check("low-confidence scenario flags review", "Review recommended" in ch.text("#auditList"))

            # ---- Deaf-in-the-loop feedback
            seg_id = ch.evaluate("document.querySelector('#segmentList .segment-item .segment-meta').textContent.split(' ')[0]")
            ch.evaluate("document.querySelector('#segmentList .segment-item button').click()")
            ch.wait_for("document.querySelector('#segmentList textarea') !== null")
            corrected = "Please bring your insurance card and photo ID to the visit."
            ch.evaluate(
                "(() => { const ta = document.querySelector('#segmentList textarea'); ta.value = %s; ta.nextElementSibling.click(); return true; })()"
                % json.dumps(corrected)
            )
            ch.wait_for("document.getElementById('translateStatus').textContent.includes('feedback')")
            fb_status = ch.text("#translateStatus")
            checks.check("Deaf-in-the-loop correction submitted", "bad feedback" in fb_status and "correction" in fb_status, fb_status)
            checks.check("correction visible in segment list", corrected in ch.text("#segmentList"))
            checks.check("correction reflected in SRT preview", corrected[:30] in ch.text("#exportPreview"))
            ch.evaluate("document.querySelectorAll('#segmentList .segment-item')[1].querySelectorAll('button')[1].click()")
            ch.wait_for("document.getElementById('translateStatus').textContent.includes('good feedback')")
            checks.check("Mark Accurate sends good feedback", "good feedback" in ch.text("#translateStatus"))

            # ---- Subtitle export downloads
            ch.click("#btnPreviewVtt")
            checks.check("VTT preview toggles", ch.text("#exportPreview").startswith("WEBVTT"))
            ch.click("#btnPreviewSrt")
            ch.click("#btnDownloadSrt")
            srt = ch.wait_for_download(".srt")
            srt_txt = srt.read_text(encoding="utf-8")
            checks.check("SRT download valid", "-->" in srt_txt and srt_txt.lstrip().startswith("1") and corrected[:20] in srt_txt, srt.name)
            ch.click("#btnDownloadVtt")
            vtt = ch.wait_for_download(".vtt")
            checks.check("VTT download valid", vtt.read_text(encoding="utf-8").startswith("WEBVTT"), vtt.name)
            ch.click("#btnDownloadMd")
            md = ch.wait_for_download(".md")
            checks.check("Markdown transcript download", "Transcript" in md.read_text(encoding="utf-8"), md.name)
            ch.click("#btnDownloadJson")
            js = ch.wait_for_download(".json")
            checks.check("JSON download parses", isinstance(json.loads(js.read_text(encoding="utf-8")), dict), js.name)

            # ---- Empty signing edge case
            ch.set_value("#scenarioSelect", "empty_signing")
            ch.click("#btnRunTranslate")
            ch.wait_for("document.getElementById('translateStatus').textContent.includes('empty_signing')")
            empty_status = ch.text("#translateStatus")
            checks.check("empty clip shows empty-state note", ch.evaluate("document.getElementById('emptySegmentsNote') !== null"), empty_status)
            checks.check("empty clip KPIs are N/A / 0.0 CPS / score 0 (no NaN)", ch.text("#kpiConfidence") == "N/A" and ch.text("#kpiCps").startswith("0.0") and ch.text("#kpiScore").startswith("0 ") and "NaN" not in ch.text("#kpiCps"),
                         f"{ch.text('#kpiConfidence')} / {ch.text('#kpiCps')} / {ch.text('#kpiScore')}")
            checks.check("empty clip SRT preview empty & valid", ch.text("#exportPreview").strip() == "")
            ch.click("#btnPreviewVtt")
            checks.check("empty clip VTT preview is WEBVTT header", ch.text("#exportPreview").strip().startswith("WEBVTT") and "-->" not in ch.text("#exportPreview"), repr(ch.text("#exportPreview")))
            ch.click("#btnPreviewSrt")
            for f in dl.iterdir():
                f.unlink()
            ch.click("#btnDownloadVtt")
            vtt2 = ch.wait_for_download(".vtt")
            checks.check("empty clip VTT download valid", vtt2.read_text(encoding="utf-8").startswith("WEBVTT"))
            bad = visible_text_has_bad_tokens(ch)
            checks.check("no undefined/NaN visible after empty clip", bad == "", bad)

            # ---- File-size guard (client-side)
            guard = ch.evaluate(
                """(() => {
                  const inp = document.getElementById('videoFileInput');
                  const dt = new DataTransfer();
                  const f = new File([new Uint8Array(1024)], 'huge_asl.mp4', {type: 'video/mp4'});
                  Object.defineProperty(f, 'size', {value: 3 * 1024 * 1024 * 1024});
                  dt.items.add(f);
                  inp.files = dt.files;
                  inp.dispatchEvent(new Event('change', {bubbles: true}));
                  return document.getElementById('fileGuardStatus').textContent;
                })()"""
            )
            checks.check("client-side large-file guard rejects 3 GB file", "File too large" in guard, guard)
            up = ch.evaluate(
                """(async () => {
                  const inp = document.getElementById('videoFileInput');
                  const dt = new DataTransfer();
                  dt.items.add(new File([new Uint8Array(2048)], 'asl_small.mp4', {type: 'video/mp4'}));
                  inp.files = dt.files;
                  inp.dispatchEvent(new Event('change', {bubbles: true}));
                  document.getElementById('btnRunTranslate').click();
                  for (let i = 0; i < 50; i++) {
                    const t = document.getElementById('translateStatus').textContent;
                    if (t.includes('upload accepted') || t.includes('HTTP') || t.includes('failed')) return t;
                    await new Promise(r => setTimeout(r, 100));
                  }
                  return document.getElementById('translateStatus').textContent;
                })()""",
                await_promise=True,
            )
            checks.check("small file streams to /api/upload in DEMO_REPLAY", "upload accepted" in str(up) and "2048 bytes" in str(up), up)
            ch.evaluate("document.getElementById('videoFileInput').value = ''; document.getElementById('videoFileInput').dispatchEvent(new Event('change')); true")

            # ---- Tab 2: avatar + meeting summary
            ch.set_value("#scenarioSelect", "product_standup")
            ch.click("#btnRunTranslate")
            ch.wait_for("document.getElementById('translateStatus').textContent.includes('product_standup')")
            ch.click("#tab-meeting")
            before = ch.evaluate("document.querySelectorAll('#meetingTimeline .segment-item').length")
            ch.set_value("#replyText", "Action item: Jordan will share the captioned slide deck before 5 PM today.")
            ch.set_value("#bgSelect", ch.evaluate("document.querySelector('#bgSelect option:last-child').value"))
            ch.click("#btnGenerateAvatar")
            ch.pump(0.3)
            after = ch.evaluate("document.querySelectorAll('#meetingTimeline .segment-item').length")
            avatar_status = ch.text("#avatarResult")
            checks.check("signing avatar reply generated and appended", after == before + 1 and "avatar" in avatar_status.lower(), avatar_status)
            turns = ch.text("#sumTurns")
            actions = ch.text("#sumActions")
            checks.check("meeting summary KPIs populated", turns.isdigit() and int(turns) >= 7 and actions.isdigit() and int(actions) >= 1,
                         f"turns={turns}, actions={actions}")
            checks.check("decisions & action items listed", "decided" in ch.text("#decisionsList").lower() and "Jordan" in ch.text("#actionsList"))
            ch.evaluate("window.speechSynthesis && window.speechSynthesis.cancel && window.speechSynthesis.cancel()")
            ch.click("#btnSpeakTranscript")
            ch.pump(0.3)
            checks.check("speak transcript responds", ch.text("#avatarResult").strip() != "")
            ch.evaluate("window.speechSynthesis && window.speechSynthesis.cancel()")

            # ---- Tab 3: WebRTC handshake + BYOK
            ch.click("#tab-realtime")
            ch.click("#btnMintSecret")
            checks.check("WebRTC handshake payload shown", "client_secrets" in ch.text("#webrtcPreview"))

            ch.set_value("#byokKey", "not-a-real-key")
            ch.click("#btnApplyKey")
            ch.pump(0.2)
            banner_visible = ch.evaluate("!document.getElementById('byokErrorBanner').hidden && document.getElementById('byokErrorBanner').classList.contains('visible')")
            checks.check("BYOK invalid format shows error banner", banner_visible, ch.text("#byokErrorMsg"))
            checks.check("invalid key keeps DEMO_REPLAY badge", ch.text("#modeBadge") == "DEMO_REPLAY")

            secret = "s8k_sk_THISSHOULDNEVERAPPEAR"
            ch.set_value("#byokKey", secret)
            ch.click("#btnApplyKey")
            ch.pump(0.2)
            dom = str(ch.evaluate("document.documentElement.outerHTML"))
            checks.check("secret key rejected in browser with guidance", "SECRET key" in ch.text("#byokErrorMsg"))
            checks.check("rejected key text not leaked into DOM or input", "THISSHOULDNEVERAPPEAR" not in dom and ch.evaluate("document.getElementById('byokKey').value") == "")

            ch.click("#btnBannerFallback")
            ch.pump(0.2)
            checks.check("banner fallback button hides banner", ch.evaluate("document.getElementById('byokErrorBanner').hidden"))

            ch.set_value("#byokKey", "s8k_pk_e2e_format_ok_123")
            ch.click("#btnApplyKey")
            ch.pump(0.2)
            checks.check("valid publishable format switches to LIVE BYOK", ch.text("#modeBadge") == "LIVE BYOK")
            ch.click("#btnClearKey")
            ch.pump(0.2)
            checks.check("reset returns to DEMO_REPLAY instantly", ch.text("#modeBadge") == "DEMO_REPLAY")

            # ---- Accessibility toggles
            ch.click("#btnContrast")
            ch.click("#btnFontUp")
            checks.check("high contrast toggle", ch.evaluate("document.documentElement.classList.contains('high-contrast')"))
            ch.click("#btnContrast")

            # overflow
            ov = ch.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
            checks.check("no horizontal overflow (desktop)", int(ov) <= 0, f"{ov}px")

            if screenshot_dir:
                screenshot_dir.mkdir(parents=True, exist_ok=True)
                ch.click("#tab-subtitles")
                ch.screenshot(screenshot_dir / "e2e_tab1.png")

            errs = ch.error_summary()
            checks.check("0 console errors", not errs["console_errors"], errs["console_errors"])
            checks.check("0 page errors", not errs["page_errors"], errs["page_errors"])
            checks.check("0 failed network requests", not errs["failed_requests"], errs["failed_requests"])
            checks.check("0 HTTP >= 400 responses", not errs["http_errors"], errs["http_errors"])
            checks.check("0 external network requests", not errs["external_requests"], errs["external_requests"])
            summary = {"server_mode": health["mode"], "checks": checks.results, "errors": errs,
                       "passed": len(checks.results) - len(checks.failed), "total": len(checks.results)}
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3)

    if report_path:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    ok = not checks.failed
    print(f"E2E RESULT: {summary.get('passed')}/{summary.get('total')} checks passed — {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--report", type=Path, default=None)
    ap.add_argument("--screenshots", type=Path, default=None)
    args = ap.parse_args()
    _ = time
    return run(args.report, args.screenshots)


if __name__ == "__main__":
    raise SystemExit(main())
