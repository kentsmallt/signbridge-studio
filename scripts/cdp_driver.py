"""Minimal headless Chrome DevTools Protocol driver for SignBridge Studio.

Uses the ``websockets`` package (already installed on the box). No Playwright needed.
Captures console errors, uncaught page exceptions, failed network requests and HTTP >= 400
responses, supports downloads, screenshots and CDP screencast frame capture.
"""

from __future__ import annotations

import base64
import json
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

from websockets.sync.client import connect


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def find_chrome() -> str:
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        p = shutil.which(name)
        if p:
            return p
    raise RuntimeError("No Chrome/Chromium binary found")


def chrome_available() -> bool:
    try:
        find_chrome()
        return True
    except RuntimeError:
        return False


class HeadlessChrome:
    def __init__(self, width: int = 1920, height: int = 1080, download_dir: Path | None = None) -> None:
        self.width = width
        self.height = height
        self.port = free_port()
        self.profile = tempfile.mkdtemp(prefix="signbridge_chrome_")
        self.download_dir = Path(download_dir or tempfile.mkdtemp(prefix="signbridge_dl_"))
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.proc: subprocess.Popen[bytes] | None = None
        self.ws: Any = None
        self._id = 0
        self.console_errors: list[str] = []
        self.page_errors: list[str] = []
        self.failed_requests: list[str] = []
        self.http_errors: list[str] = []
        self.requests: list[str] = []
        self._req_urls: dict[str, str] = {}
        self.screencast_frames: list[tuple[float, bytes]] = []
        self.screencast_active = False

    def __enter__(self) -> "HeadlessChrome":
        self.proc = subprocess.Popen(
            [
                find_chrome(),
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                "--disable-dev-shm-usage",
                "--hide-scrollbars",
                "--mute-audio",
                "--no-first-run",
                "--disable-extensions",
                "--force-device-scale-factor=1",
                f"--window-size={self.width},{self.height}",
                f"--user-data-dir={self.profile}",
                f"--remote-debugging-port={self.port}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ws_url = None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and ws_url is None:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list", timeout=2) as r:
                    for t in json.loads(r.read().decode()):
                        if t.get("type") == "page":
                            ws_url = t["webSocketDebuggerUrl"]
                            break
            except Exception:
                time.sleep(0.15)
        if ws_url is None:
            raise RuntimeError("Chrome CDP endpoint did not come up")
        self.ws = connect(ws_url, max_size=256 * 1024 * 1024, open_timeout=10)
        for m in ("Page.enable", "Runtime.enable", "Network.enable", "Log.enable"):
            self.call(m)
        self.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": self.width, "height": self.height, "deviceScaleFactor": 1, "mobile": False},
        )
        try:
            self.call(
                "Browser.setDownloadBehavior",
                {"behavior": "allow", "downloadPath": str(self.download_dir), "eventsEnabled": True},
            )
        except RuntimeError:
            self.call("Page.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(self.download_dir)})
        return self

    def __exit__(self, *exc: Any) -> None:
        try:
            if self.ws is not None:
                self.ws.close()
        except Exception:
            pass
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        shutil.rmtree(self.profile, ignore_errors=True)

    def _handle_event(self, msg: dict[str, Any]) -> None:
        method = msg.get("method", "")
        p = msg.get("params", {})
        if method == "Runtime.consoleAPICalled" and p.get("type") in ("error", "assert"):
            self.console_errors.append(" ".join(str(a.get("value", a.get("description", ""))) for a in p.get("args", [])))
        elif method == "Runtime.exceptionThrown":
            d = p.get("exceptionDetails", {})
            desc = (d.get("exception") or {}).get("description") or d.get("text", "")
            self.page_errors.append(str(desc))
        elif method == "Log.entryAdded" and p.get("entry", {}).get("level") == "error":
            e = p["entry"]
            if e.get("source") == "network":
                return  # counted via Network.* events
            self.console_errors.append(str(e.get("text", "")))
        elif method == "Network.requestWillBeSent":
            url = p.get("request", {}).get("url", "")
            self._req_urls[p.get("requestId", "")] = url
            self.requests.append(url)
        elif method == "Network.loadingFailed":
            if not p.get("canceled"):
                self.failed_requests.append(f"{self._req_urls.get(p.get('requestId', ''), '?')} :: {p.get('errorText')}")
        elif method == "Network.responseReceived":
            resp = p.get("response", {})
            if int(resp.get("status", 0)) >= 400:
                self.http_errors.append(f"HTTP {resp.get('status')} {resp.get('url')}")
        elif method == "Page.screencastFrame":
            if self.screencast_active:
                ts = float(p.get("metadata", {}).get("timestamp") or time.time())
                self.screencast_frames.append((ts, base64.b64decode(p["data"])))
            try:
                self._send("Page.screencastFrameAck", {"sessionId": p["sessionId"]})
            except Exception:
                pass

    def _send(self, method: str, params: dict[str, Any] | None = None) -> int:
        self._id += 1
        self.ws.send(json.dumps({"id": self._id, "method": method, "params": params or {}}))
        return self._id

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 30.0) -> dict[str, Any]:
        mid = self._send(method, params)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"CDP timeout waiting for {method}")
            try:
                raw = self.ws.recv(timeout=remaining)
            except TimeoutError as exc:
                raise TimeoutError(f"CDP timeout waiting for {method}") from exc
            msg = json.loads(raw)
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return dict(msg.get("result", {}))
            if "method" in msg:
                self._handle_event(msg)

    def pump(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            try:
                raw = self.ws.recv(timeout=remaining)
            except TimeoutError:
                return
            msg = json.loads(raw)
            if "method" in msg:
                self._handle_event(msg)

    def navigate(self, url: str, wait: float = 1.0) -> None:
        self.call("Page.navigate", {"url": url})
        self.pump(wait)

    def evaluate(self, expr: str, await_promise: bool = False) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": await_promise},
        )
        if "exceptionDetails" in res:
            d = res["exceptionDetails"]
            raise RuntimeError(f"JS error: {(d.get('exception') or {}).get('description') or d.get('text')}")
        return res.get("result", {}).get("value")

    def wait_for(self, expr: str, timeout: float = 10.0, interval: float = 0.1) -> Any:
        deadline = time.monotonic() + timeout
        last: Any = None
        while time.monotonic() < deadline:
            last = self.evaluate(expr)
            if last:
                return last
            self.pump(interval)
        raise TimeoutError(f"Condition not met in {timeout}s: {expr} (last={last!r})")

    def click(self, selector: str) -> None:
        ok = self.evaluate(
            "(() => { const el = document.querySelector(%s); if (!el) return false;"
            " el.scrollIntoView({block: 'center'}); el.click(); return true; })()" % json.dumps(selector)
        )
        if not ok:
            raise RuntimeError(f"Element not found: {selector}")

    def set_value(self, selector: str, value: str) -> None:
        ok = self.evaluate(
            "(() => { const el = document.querySelector(%s); if (!el) return false; el.value = %s;"
            " el.dispatchEvent(new Event('input', {bubbles: true}));"
            " el.dispatchEvent(new Event('change', {bubbles: true})); return true; })()"
            % (json.dumps(selector), json.dumps(value))
        )
        if not ok:
            raise RuntimeError(f"Element not found: {selector}")

    def text(self, selector: str) -> str:
        return str(self.evaluate("(document.querySelector(%s) || {}).textContent || ''" % json.dumps(selector)) or "")

    def screenshot(self, path: Path) -> None:
        res = self.call("Page.captureScreenshot", {"format": "png"})
        path.write_bytes(base64.b64decode(res["data"]))

    def wait_for_download(self, suffix: str, timeout: float = 10.0) -> Path:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            files = [f for f in self.download_dir.iterdir() if f.name.endswith(suffix) and not f.name.endswith(".crdownload")]
            if files:
                return max(files, key=lambda f: f.stat().st_mtime)
            self.pump(0.2)
        raise TimeoutError(f"Download *{suffix} did not appear in {self.download_dir}")

    def error_summary(self) -> dict[str, Any]:
        return {
            "console_errors": list(self.console_errors),
            "page_errors": list(self.page_errors),
            "failed_requests": list(self.failed_requests),
            "http_errors": list(self.http_errors),
            "request_count": len(self.requests),
            "external_requests": sorted({u for u in self.requests if not u.startswith(("http://127.0.0.1", "http://localhost", "data:", "blob:", "about:"))}),
        }
