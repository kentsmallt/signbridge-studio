#!/usr/bin/env python3
"""One-command 1080p demo video pipeline for SignBridge Studio (IRIS 5 Hackathon).

    python3 scripts/record_demo.py                      # DEMO_REPLAY (offline, $0)
    SIGN_SPEAK_API_KEY=s8k_sk_... python3 scripts/record_demo.py --mode live --video-url https://.../asl.mp4

Pipeline: local SignBridge server -> headless Chrome 1920x1080 via CDP screencast ->
drives the full demo workflow -> FFmpeg composes constant-30fps H.264 yuv420p MP4 with
burned-in narration captions + a soft mov_text subtitle track, plus sidecar .srt.

Outputs (default): artifacts/signbridge-demo-1080p.mp4, .srt, -report.json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from cdp_driver import HeadlessChrome  # noqa: E402
from signbridge.client import SignSpeakClient, classify_api_key  # noqa: E402
from signbridge.server import create_server  # noqa: E402

FPS = 30

Step = tuple[str, Callable[[], None]]


def srt_ts(sec: float) -> str:
    ms = int(round(max(0.0, sec) * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


OVERLAY_JS = r'''
(() => {
  if (document.getElementById('demoOverlay')) return true;
  const css = document.createElement('style');
  css.textContent = `
    #demoOverlay{position:fixed;inset:0;z-index:99999;display:flex;align-items:center;justify-content:center;
      background:radial-gradient(circle at 30% 20%,#13264a 0%,#070d1a 70%);color:#f3f6fc;font-family:Inter,system-ui,sans-serif;
      transition:opacity .45s ease;opacity:0;pointer-events:none;padding:80px 140px 260px;box-sizing:border-box}
    #demoOverlay.show{opacity:1}
    #demoOverlay .inner{max-width:1500px;text-align:center}
    #demoOverlay h1{font-size:84px;margin:0 0 24px;letter-spacing:-1px}
    #demoOverlay h1 span{color:#38bdf8}
    #demoOverlay p{font-size:38px;line-height:1.4;color:#c9d6ef;margin:12px 0}
    #demoOverlay .pill{display:inline-block;margin:10px 8px;padding:10px 26px;border-radius:999px;border:2px solid #38bdf8;font-size:30px;color:#e6f4ff}
    #demoCaptionBar{position:fixed;left:0;right:0;bottom:0;height:176px;z-index:99998;background:rgba(3,7,16,.94);
      border-top:3px solid #38bdf8;display:flex;align-items:center;justify-content:center;padding:14px 90px;box-sizing:border-box;pointer-events:none}
    #demoCaptionBar div{color:#fff;font-family:Inter,system-ui,sans-serif;font-size:36px;line-height:1.32;text-align:center;font-weight:600;max-width:1700px}
    #demoStepChip{position:fixed;top:18px;right:24px;z-index:99997;background:#38bdf8;color:#04131f;font:700 24px Inter,system-ui,sans-serif;
      padding:8px 20px;border-radius:999px;pointer-events:none}
    body{padding-bottom:190px !important}
  `;
  document.head.appendChild(css);
  const ov = document.createElement('div'); ov.id = 'demoOverlay';
  ov.innerHTML = '<div class="inner"></div>';
  const bar = document.createElement('div'); bar.id = 'demoCaptionBar'; bar.innerHTML = '<div></div>';
  const chip = document.createElement('div'); chip.id = 'demoStepChip'; chip.textContent = 'SignBridge Studio';
  document.body.appendChild(ov); document.body.appendChild(bar); document.body.appendChild(chip);
  window.__demo = {
    overlay(html){ ov.querySelector('.inner').innerHTML = html; ov.classList.add('show'); },
    hideOverlay(){ ov.classList.remove('show'); },
    caption(t){ bar.firstChild.textContent = t || ''; },
    chip(t){ chip.textContent = t; }
  };
  return true;
})()
'''


class Recorder:
    def __init__(self, ch: HeadlessChrome, base: str, mode: str, video_url: str | None, scale: float) -> None:
        self.ch = ch
        self.base = base
        self.mode = mode
        self.video_url = video_url
        self.scale = scale
        self.t0 = 0.0
        self.captions: list[tuple[float, float, str]] = []
        self.steps_log: list[dict[str, Any]] = []
        self._caption_open: tuple[float, str] | None = None

    def now(self) -> float:
        return time.monotonic() - self.t0

    def js(self, expr: str, await_promise: bool = False) -> Any:
        return self.ch.evaluate(expr, await_promise=await_promise)

    def caption(self, text: str) -> None:
        t = self.now()
        if self._caption_open is not None:
            self.captions.append((self._caption_open[0], t, self._caption_open[1]))
        self._caption_open = (t, text) if text else None

    def hold(self, seconds: float) -> None:
        self.ch.pump(max(0.05, seconds * self.scale))

    def chip(self, text: str) -> None:
        self.js(f"window.__demo.chip({json.dumps(text)})")

    def overlay(self, html: str) -> None:
        self.js(f"window.__demo.overlay({json.dumps(html)})")

    def scroll_to(self, selector: str, block: str = "center") -> None:
        self.js(
            "(() => { const el = document.querySelector(%s); if (el) el.scrollIntoView({block: %s, behavior: 'instant'}); return true; })()"
            % (json.dumps(selector), json.dumps(block))
        )

    def run(self) -> None:
        ch = self.ch
        ch.navigate(self.base + "/", wait=1.2)
        ch.wait_for("document.querySelectorAll('#segmentList .segment-item').length > 0")
        self.js(OVERLAY_JS)
        ch.call(
            "Page.startScreencast",
            {"format": "jpeg", "quality": 92, "maxWidth": 1920, "maxHeight": 1080, "everyNthFrame": 1},
        )
        ch.screencast_active = True
        self.t0 = time.monotonic()
        live = self.mode == "live"
        mode_label = "LIVE Sign-Speak IRIS 5 API" if live else "DEMO_REPLAY (deterministic, offline)"

        # ---- 0:00 title card
        self.chip("SignBridge Studio • IRIS 5")
        self.overlay(
            "<h1>Sign<span>Bridge</span> Studio</h1>"
            "<p>Bidirectional ASL subtitles, Deaf-in-the-loop correction<br>&amp; an accessible meeting hub</p>"
            f"<div><span class='pill'>Powered by Sign-Speak IRIS 5 API</span><span class='pill'>{mode_label}</span>"
            "<span class='pill'>WCAG-AA • Zero CDN • MIT</span></div>"
        )
        self.caption(
            "Millions of Deaf people sign every day, yet standups, clinic visits and classrooms still assume everyone speaks or types."
        )
        self.hold(8)
        self.caption("Meet SignBridge Studio: a bidirectional ASL subtitle and accessible meeting workstation powered by Sign-Speak's IRIS 5 API.")
        self.hold(7)
        self.js("window.__demo.hideOverlay()")
        self.hold(1.0)

        # ---- Tab 1 translation
        self.chip("Tab 1 • ASL → Subtitles")
        ch.click("#tab-subtitles")
        self.scroll_to("#panel-subtitles", "start")
        ch.set_value("#scenarioSelect", "product_standup")
        ch.set_value("#modelSelect", "iris.5.glance")
        self.caption("Tab 1: choose an IRIS 5 model and add an optional domain hint, such as sprint-release vocabulary.")
        self.hold(6)
        if live and self.video_url:
            ch.set_value("#videoUrlInput", self.video_url)
        ch.click("#btnRunTranslate")
        ch.wait_for("document.getElementById('translateStatus').textContent.includes('loaded') || document.getElementById('translateStatus').textContent.includes('completed')", timeout=240)
        self.caption("Run ASL to Subtitles: the Python client calls POST /v1/sign/translations and polls the background job until IRIS 5 returns timed English segments.")
        self.hold(8)
        self.scroll_to("#segmentList")
        self.caption("The built-in WCAG / DCMP Caption Auditor checks reading speed (20 CPS or less), line length (42 characters or less) and request confidence.")
        self.hold(8)
        self.scroll_to("#exportPreview")
        ch.click("#btnPreviewVtt")
        self.hold(3)
        ch.click("#btnPreviewSrt")
        self.caption("Captions export as standards-compliant SRT, WebVTT, Markdown transcript and JSON.")
        self.hold(5)

        # ---- low confidence + Deaf-in-the-loop
        self.chip("Tab 1 • Deaf-in-the-Loop Correction")
        self.scroll_to("#panel-subtitles", "start")
        ch.set_value("#scenarioSelect", "medical_intake")
        ch.click("#btnRunTranslate")
        ch.wait_for("document.getElementById('translateStatus').textContent.includes('medical_intake') || document.getElementById('translateStatus').textContent.includes('completed')", timeout=240)
        self.caption("Clinic intake: request confidence is 72%, below the 75% review threshold, so SignBridge flags the captions for human review.")
        self.scroll_to("#auditList")
        self.hold(8)
        self.scroll_to("#segmentList")
        self.js("document.querySelector('#segmentList .segment-item button').click(); true")
        ch.wait_for("document.querySelector('#segmentList textarea') !== null")
        corrected = "Please bring your insurance card and photo ID to the appointment."
        # type gradually for a natural look
        for i in range(1, len(corrected) + 1, 4):
            self.js(
                "(() => { const ta = document.querySelector('#segmentList textarea'); ta.value = %s; return true; })()"
                % json.dumps(corrected[:i])
            )
            self.hold(0.12)
        self.js(
            "(() => { const ta = document.querySelector('#segmentList textarea'); ta.value = %s; return true; })()" % json.dumps(corrected)
        )
        self.caption("The signer edits the caption inline and submits a structured correction through POST /v1/feedback.")
        self.hold(4)
        self.js("document.querySelector('#segmentList textarea').nextElementSibling.click(); true")
        ch.wait_for("document.getElementById('translateStatus').textContent.includes('feedback')")
        self.scroll_to("#exportPreview")
        self.caption("The correction updates the timeline and the SRT / WebVTT exports immediately. Deaf users stay in the loop.")
        self.hold(7)

        # ---- Tab 2 meeting hub
        self.chip("Tab 2 • Bidirectional Meeting Hub")
        ch.click("#tab-meeting")
        self.scroll_to("#panel-meeting", "start")
        self.caption("Tab 2, the Bidirectional Meeting Hub: hearing teammates type a reply that becomes a 720p signing avatar.")
        self.hold(6)
        ch.set_value("#replyText", "Action item: Jordan will share the captioned slide deck before 5 PM today.")
        ch.click("#btnGenerateAvatar")
        self.hold(1)
        self.caption("Generate ASL Avatar Reply calls POST /v1/sign/generations and appends the turn to the shared meeting timeline.")
        self.scroll_to("#meetingTimeline")
        self.hold(7)
        self.scroll_to("#decisionsList")
        self.caption("Both directions merge into one timeline; SignBridge deterministically extracts decisions, action items and open questions.")
        self.hold(8)

        # ---- Tab 3 realtime + accessibility + BYOK guard
        self.chip("Tab 3 • Live Camera & API Config")
        ch.click("#tab-realtime")
        self.scroll_to("#panel-realtime", "start")
        ch.click("#btnMintSecret")
        self.caption("Tab 3: real-time captions use single-use s8k_cs_ WebRTC secrets, pairing iris.5.glimpse interim captions with iris.5.glance finals.")
        self.hold(8)
        self.scroll_to("#byokKey")
        ch.set_value("#byokKey", "not-a-valid-key")
        ch.click("#btnApplyKey")
        self.hold(0.5)
        self.scroll_to("#byokErrorBanner")
        self.caption("Bring-your-own-key safety: an invalid key shows a clear error banner, the key text is never echoed, and DEMO_REPLAY stays available.")
        self.hold(7)
        ch.click("#btnBannerFallback")
        self.hold(1)
        self.scroll_to("body", "start")
        self.js("window.scrollTo(0, 0); true")
        ch.click("#btnContrast")
        self.caption("WCAG-AA controls: High Contrast, A-/A/A+ font scaling and Reduced Motion, all keyboard accessible.")
        self.hold(3)
        ch.click("#btnFontUp")
        self.hold(2)
        ch.click("#btnMotion")
        self.hold(3)
        ch.click("#btnContrast")
        ch.click("#btnFontReset")

        # ---- end card with real test evidence
        self.chip("Quality Gates")
        pytest_line, gate_line = self.evidence()
        self.overlay(
            "<h1>Built to <span>submit</span></h1>"
            f"<p>{pytest_line}</p><p>{gate_line}</p>"
            "<p>Retries with backoff • 429 Retry-After • chunked uploads • empty-clip safe • BYOK guards</p>"
            "<div><span class='pill'>MIT License</span><span class='pill'>Zero external CDN</span><span class='pill'>Sign-Speak IRIS 5</span></div>"
            "<p style='margin-top:30px'>SignBridge Studio makes every meeting speak ASL.</p>"
        )
        self.caption(f"Hardened for real API use and verified: {pytest_line}; {gate_line}. Zero external CDN dependencies, MIT licensed.")
        self.hold(8)
        self.caption("SignBridge Studio makes every meeting speak ASL.")
        self.hold(5)
        self.caption("")
        ch.screencast_active = False
        ch.call("Page.stopScreencast")
        ch.pump(0.3)

    def evidence(self) -> tuple[str, str]:
        pytest_line = "pytest -W error: see report"
        try:
            r = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "-W", "error", "-p", "no:cacheprovider"],
                cwd=ROOT, capture_output=True, text=True, timeout=600,
                env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "SIGNBRIDGE_SKIP_E2E": "1"},
            )
            last = [ln for ln in r.stdout.strip().splitlines() if ln.strip()][-1]
            pytest_line = f"pytest -W error: {last}"
        except Exception as exc:  # pragma: no cover
            pytest_line = f"pytest: {exc}"
        gate_line = "qa_html_gate.py: n/a"
        gate = Path("/workspace/money-swarm/qa-redteam/qa_html_gate.py")
        if gate.is_file():
            g = subprocess.run([sys.executable, str(gate), str(ROOT / "docs" / "index.html")], capture_output=True, text=True, timeout=300)
            first = g.stdout.strip().splitlines()[0] if g.stdout.strip() else ""
            total = [ln for ln in g.stdout.splitlines() if ln.startswith("TOTAL")]
            gate_line = f"qa_html_gate.py: {first.split('(', 1)[1].rstrip(')') if '(' in first else ''} — {total[0] if total else ''}".strip()
        return pytest_line, gate_line


def compose(frames: list[tuple[float, bytes]], captions: list[tuple[float, float, str]], t0_epoch_offset: float,
            workdir: Path, out_mp4: Path, out_srt: Path) -> dict[str, Any]:
    frames_dir = workdir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    # Normalize timestamps: CDP metadata timestamp is epoch seconds.
    ts = [f[0] for f in frames]
    base = ts[0]
    rel = [max(0.0, t - base) for t in ts]
    lines: list[str] = []
    for i, ((_, data), t) in enumerate(zip(frames, rel)):
        fp = frames_dir / f"f{i:05d}.jpg"
        fp.write_bytes(data)
        nxt = rel[i + 1] if i + 1 < len(rel) else t + 1.0 / FPS
        dur = max(1e-3, nxt - t)
        lines.append(f"file '{fp.as_posix()}'")
        lines.append(f"duration {dur:.4f}")
    lines.append(f"file '{(frames_dir / f'f{len(frames) - 1:05d}.jpg').as_posix()}'")
    concat = workdir / "frames.txt"
    concat.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Captions: shift so that t=0 is first frame.
    shift = t0_epoch_offset - base
    srt_lines: list[str] = []
    idx = 0
    for start, end, text in captions:
        s, e = start + shift, end + shift
        if e <= 0 or not text.strip():
            continue
        idx += 1
        srt_lines.append(f"{idx}\n{srt_ts(max(0.0, s))} --> {srt_ts(e)}\n{text.strip()}\n")
    out_srt.write_text("\n".join(srt_lines), encoding="utf-8")

    srt_escaped = str(out_srt).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    style = (
        "FontName=DejaVu Sans,FontSize=17,Bold=1,PrimaryColour=&H00FFFFFF,OutlineColour=&H00100703,"
        "BackColour=&H00100703,BorderStyle=1,Outline=1.2,Shadow=0,Alignment=2,MarginV=20"
    )
    vf = (
        f"fps={FPS},scale=1920:1080:force_original_aspect_ratio=decrease:in_range=full:out_range=tv,"
        f"pad=1920:1080:(ow-iw)/2:(oh-ih)/2:color=0x070d1a,subtitles='{srt_escaped}':force_style='{style}',format=yuv420p"
    )
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "concat", "-safe", "0", "-i", str(concat),
        "-i", str(out_srt),
        "-vf", vf,
        "-map", "0:v:0", "-map", "1:s:0",
        "-c:v", "libx264", "-preset", "medium", "-crf", "19", "-profile:v", "high", "-pix_fmt", "yuv420p",
        "-color_range", "tv",
        "-r", str(FPS), "-c:s", "mov_text", "-metadata:s:s:0", "language=eng",
        "-movflags", "+faststart",
        str(out_mp4),
    ]
    subprocess.run(cmd, check=True)
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=index,codec_type,codec_name,width,height,pix_fmt,r_frame_rate,nb_frames:format=duration,size",
         "-of", "json", str(out_mp4)],
        capture_output=True, text=True, check=True,
    )
    decoded = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out_mp4), "-f", "null", "-"], capture_output=True, text=True)
    result = dict(json.loads(probe.stdout))
    result["decode_check"] = {"returncode": decoded.returncode, "errors": decoded.stderr.strip()[:500]}
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=("auto", "demo", "live"), default="auto",
                    help="auto = live if SIGN_SPEAK_API_KEY is set, else DEMO_REPLAY")
    ap.add_argument("--video-url", default=os.environ.get("SIGNBRIDGE_DEMO_VIDEO_URL"),
                    help="HTTPS ASL video URL used for the live translation step")
    ap.add_argument("--output", type=Path, default=ROOT / "artifacts" / "signbridge-demo-1080p.mp4")
    ap.add_argument("--speed", type=float, default=1.0, help="hold-time multiplier (1.0 = scripted timing)")
    ap.add_argument("--keep-frames", action="store_true")
    args = ap.parse_args()

    key = os.environ.get("SIGN_SPEAK_API_KEY", "").strip()
    mode = args.mode
    if mode == "auto":
        mode = "live" if key else "demo"
    if mode == "live":
        info = classify_api_key(key)
        if not info["ok_for_server"]:
            print(f"ERROR: --mode live requires a usable SIGN_SPEAK_API_KEY ({info['kind']}). Nothing was recorded.", file=sys.stderr)
            return 2
        client = SignSpeakClient(api_key=key)
    else:
        client = SignSpeakClient(api_key="")
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        print("ERROR: ffmpeg/ffprobe not found", file=sys.stderr)
        return 2

    out_mp4 = args.output.resolve()
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    out_srt = out_mp4.with_suffix(".srt")

    srv = create_server(host="127.0.0.1", port=0, client=client)
    port = int(srv.server_address[1])
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    print(f"[record_demo] server {base} mode={client.mode}")
    workdir = Path(tempfile.mkdtemp(prefix="signbridge_record_"))
    started = time.monotonic()
    try:
        with HeadlessChrome(1920, 1080, download_dir=workdir / "dl") as ch:
            rec = Recorder(ch, base, mode, args.video_url, args.speed)
            rec.run()
            frames = list(ch.screencast_frames)
            errors = ch.error_summary()
            t0_epoch = time.time() - rec.now()
            captions = list(rec.captions)
            ch.screenshot(out_mp4.with_name(out_mp4.stem + "-last-frame.png"))
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3)
    print(f"[record_demo] captured {len(frames)} screencast frames in {time.monotonic() - started:.1f}s")
    if len(frames) < 10:
        print("ERROR: too few frames captured", file=sys.stderr)
        return 1
    probe = compose(frames, captions, t0_epoch, workdir, out_mp4, out_srt)
    if not args.keep_frames:
        shutil.rmtree(workdir, ignore_errors=True)
    report = {
        "mode": client.mode,
        "output": str(out_mp4),
        "srt": str(out_srt),
        "frames_captured": len(frames),
        "captions": len(captions),
        "ffprobe": probe,
        "browser_errors": errors,
        "wall_seconds": round(time.monotonic() - started, 1),
    }
    out_mp4.with_name(out_mp4.stem + "-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    bad = errors["console_errors"] or errors["page_errors"] or errors["failed_requests"] or errors["http_errors"]
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
