"""One real server with invented data for each test file, and a fresh browser page for each test."""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).parent.parent
PHONE = {"width": 390, "height": 844}
# A page can be sent to the background, hide(true), and its stream can go silent without closing, silence().
HELPERS = """let hidden = false;
const streams = [], Real = EventSource;
window.EventSource = class extends Real {
  constructor(address){
    super(address);
    streams.push(this);
    for(const kind of ['message', 'beat']) this.addEventListener(kind, event => { if(this.silent) event.stopImmediatePropagation() });
  }
};
window.silence = () => { streams.at(-1).silent = true };
Object.defineProperty(document, 'hidden', {get: () => hidden});
window.hide = value => { hidden = value; document.dispatchEvent(new Event('visibilitychange')) };"""
expect.set_options(timeout=15_000)


class Server:
    def __init__(self, folder):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        self.folder, self.url = folder, f"http://127.0.0.1:{self.port}"
        self.elsewhere = httpx.Client(base_url=f"{self.url}/api", timeout=30)  # another device of the athlete
        self.start()

    def start(self):
        with (self.folder / "server.log").open("a") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "browser_tests.server:app", "--port", str(self.port), "--timeout-graceful-shutdown", "3"],
                cwd=ROOT, env=os.environ | {"COACH_DB": str(self.folder / "coach.db"), "COACH_THINKS": "2.5"}, stdout=log, stderr=log)
        for _ in range(150):
            try:
                return httpx.get(f"{self.url}/api/setup", timeout=5).raise_for_status()
            except httpx.TransportError:
                assert self.process.poll() is None, (self.folder / "server.log").read_text()
                time.sleep(0.2)
        raise AssertionError((self.folder / "server.log").read_text())

    def stop(self):
        self.process.terminate()
        self.process.wait(20)

    def finished(self, path, **body):
        """Starts a coach run on the other device and waits for its end."""
        job = self.elsewhere.post(path, json=body or None).raise_for_status().json()
        while job["status"] == "running":
            time.sleep(0.1)
            job = self.elsewhere.get(f"/jobs/{job['id']}").json()
        assert job["status"] == "done", job

    def waiting_plan(self):
        plans = self.elsewhere.get("/proposals?kind=weekly").json()
        return next((plan["id"] for plan in plans if plan["status"] == "pending"), None)


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    server = Server(tmp_path_factory.mktemp("server"))
    yield server
    server.stop()


@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        yield browser
        browser.close()


@pytest.fixture
def page(browser, server):
    context = browser.new_context(viewport=PHONE, base_url=server.url)
    context.add_init_script(HELPERS)
    page, errors = context.new_page(), []
    page.on("pageerror", lambda e: errors.append(str(e)))
    # An answer that failed is a line of the browser's own; the tests that make one fail look at the page instead.
    page.on("console", lambda m: m.type == "error" and "Failed to load resource" not in m.text and "ERR_" not in m.text and errors.append(m.text))
    yield page
    context.close()
    assert errors == []
