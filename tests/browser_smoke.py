"""Real browser + ASGI + worker + SQLite integration; synthetic venue only.

Run after installing dev requirements and Playwright Chromium:
    python tests/browser_smoke.py
Set BROWSER_EXECUTABLE for an existing local Chromium, if needed.
"""

from contextlib import closing
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

from playwright.sync_api import expect, sync_playwright


def main():
    repo = Path(__file__).resolve().parents[1]
    evidence = repo / "screenshots"
    evidence.mkdir(exist_ok=True)
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="kucoin-browser-") as folder:
        env = dict(
            os.environ,
            FUTURES_TEST_DATA_DIR=folder,
            PYTHONPATH=os.pathsep.join([str(repo / "src"), str(repo / "tests")]),
        )
        log = Path(folder) / "server.log"
        with log.open("w") as stream:
            server = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "browser_fixture:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--log-level",
                    "warning",
                ],
                cwd=repo,
                env=env,
                stdout=stream,
                stderr=stream,
            )
            try:
                reader = urllib.request.build_opener(urllib.request.ProxyHandler({}))

                def status():
                    return json.load(reader.open(base + "/api/status", timeout=2))

                for _ in range(100):
                    try:
                        if status()["worker_online"]:
                            break
                    except (OSError, ValueError):
                        pass
                    if server.poll() is not None:
                        raise AssertionError(log.read_text())
                    time.sleep(0.1)
                else:
                    raise AssertionError("Fixture server did not become healthy")
                with sync_playwright() as p:
                    browser = p.chromium.launch(
                        headless=True,
                        executable_path=os.environ.get("BROWSER_EXECUTABLE"),
                        args=["--no-sandbox"],
                    )
                    context = browser.new_context(
                        viewport={"width": 1440, "height": 1080}, device_scale_factor=1
                    )
                    page = context.new_page()
                    failures = []
                    page.on("pageerror", lambda error: failures.append(str(error)))
                    page.goto(base)
                    expect(page.locator("#connection")).to_have_text("Connected")
                    expect(page.locator("#worker-state")).to_have_text("Entries paused")
                    expect(page.locator("#equity")).to_have_text("10,000.00")
                    page.screenshot(path=str(evidence / "overview-desktop.png"), full_page=True)
                    page.get_by_role("link", name="Market signals").click()
                    page.locator("#signals [data-command=scan]").click()
                    expect(page.locator("#signals-body")).to_contain_text("READY", timeout=15000)
                    page.locator(".signal-open[data-symbol=XBTUSDTM]").click()
                    expect(page.locator("#signal-detail")).to_contain_text("ESTIMATED STOP LOSS")
                    expect(page.locator("#signal-detail")).to_contain_text("300 / 300")
                    page.locator("#status-filter").select_option("BLOCKED")
                    expect(page.locator("#signals-body")).not_to_contain_text("READY")
                    page.locator("#status-filter").select_option("")
                    # A shared history failure must be visible without opening Inspect.
                    missing_history = Path(folder, "insufficient_history")
                    missing_history.touch()
                    page.locator("#signals [data-command=scan]").click()
                    expect(page.locator("#signals-body")).to_contain_text(
                        "Need 300 15m candles; received 200", timeout=15000
                    )
                    expect(page.locator("#scan-diagnostics")).to_contain_text("3 of 3 contracts unavailable")
                    expect(page.locator("#signals-body")).to_contain_text("Analysis unavailable")
                    expect(page.locator("#signals-body")).not_to_contain_text("No entry event")
                    expect(page.locator("#signal-detail")).to_contain_text("200 / 300")
                    with page.expect_download() as scan_download:
                        page.locator("#export-scan").click()
                    diagnostic = json.loads(Path(scan_download.value.path()).read_text())
                    assert diagnostic["mode"] == "PAPER"
                    bad_result = next(r for r in diagnostic["scan"]["results"] if r["symbol"] == "XBTUSDTM")
                    assert bad_result["reasons"] == ["Need 300 15m candles; received 200"]
                    assert [h["received_bars"] for h in bad_result["history"]] == [200, 200, 200]
                    assert "account" not in diagnostic
                    missing_history.unlink()
                    page.locator("#signals [data-command=scan]").click()
                    expect(page.locator("#signals-body")).to_contain_text("READY", timeout=15000)
                    page.get_by_role("link", name="Overview", exact=True).click()
                    page.locator("#start-paper").click()
                    expect(page.locator("#positions-body")).to_contain_text("XBTUSDTM", timeout=15000)
                    page.locator("[data-command=pause]").click()
                    expect(page.locator("#worker-state")).to_have_text("Entries paused", timeout=10000)
                    assert len(status()["account"]["positions"]) == 1
                    Path(folder, "close_fixture").touch()
                    page.get_by_role("link", name="Trade journal").click()
                    expect(page.locator("#trades-body")).to_contain_text("TARGET", timeout=15000)
                    with page.expect_download() as download:
                        page.locator("#export-trades").click()
                    exported = json.loads(Path(download.value.path()).read_text())
                    assert exported["mode"] == "paper" and len(exported["trades"]) == 1
                    assert not status()["live_enabled"]
                    page.get_by_role("link", name="Operations").click()
                    page.locator("#config-symbols").fill("XBTUSDTM")
                    page.locator("#universe-form button").click()
                    expect(page.locator("#notice")).to_contain_text("Universe saved", timeout=10000)
                    page.locator("[data-command=backup]").click()
                    expect(page.locator("#backup-status")).to_contain_text("Verified backup", timeout=10000)
                    page.get_by_role("link", name="Research lab").click()
                    page.locator("#research-form [name=start]").fill("2025-01-01")
                    page.locator("#research-form [name=end]").fill("2025-01-01")
                    page.locator("#research-form button").click()
                    expect(page.locator("#failure")).to_contain_text("start before end")
                    page.locator("#research-form [name=end]").fill("2025-01-02")
                    page.locator("#research-form button").click()
                    expect(page.locator("#research-state")).to_have_text("FAILED", timeout=15000)
                    expect(page.locator("#research-result")).not_to_have_text("")
                    page.set_viewport_size({"width": 390, "height": 844})
                    page.get_by_role("link", name="Overview", exact=True).click()
                    expect(page.locator("h1").first).to_be_visible()
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    page.screenshot(path=str(evidence / "overview-mobile.png"), full_page=True)
                    assert failures == [], failures
                    context.close()
                    browser.close()
                print(
                    "Browser integration passed: desktop/mobile, signals, paper lifecycle, pause/exits, journal export, config restart, backup, research errors; no real exchange calls."
                )
            finally:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=5)
                if server.returncode not in (0, -15, 1):
                    print(log.read_text(), file=sys.stderr)


if __name__ == "__main__":
    main()
