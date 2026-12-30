"""Capture sanitized, high-craft WolfeDen UI screenshots for wolfepack.dev (wp-643.29).

Boots an ephemeral WolfeDen server with ``--demo-data`` on a free localhost port
(100% synthetic demo fixtures — zero personal paths, keys, or live sessions),
captures Retina (1.5x) Dark & Light screenshots across Desktop, iPad, and iPhone
views into ``site/static/``, and shuts the server down cleanly.
"""
from __future__ import annotations

import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

from playwright.sync_api import sync_playwright

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SERVER_PY = REPO_ROOT / "packages" / "wolfeden" / "server.py"
OUT_DIR = REPO_ROOT / "site" / "static"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_health(base_url: str, timeout_s: float = 25.0) -> None:
    deadline = time.monotonic() + timeout_s
    last_err = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/health", timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception as exc:
            last_err = exc
        time.sleep(0.25)
    raise RuntimeError(f"WolfeDen demo server did not become healthy: {last_err}")


def _demo_beads_for_project(project_id: str) -> dict:
    """100% synthetic public-safe Beads distinct per demo project."""
    by_project = {
        "proj_demo_acme": [
            {
                "id": "ac-100",
                "title": "Initiative: Acme API Rate Limiter & Failover",
                "status": "in_progress",
                "priority": 0,
                "issue_type": "epic",
                "labels": ["initiative", "backend", "acme-api"],
                "project_id": "proj_demo_acme",
                "project_name": "Acme API",
                "updated_at": "2026-12-30T15:12:00Z",
                "created_at": "2026-12-28T18:00:00Z",
            },
            {
                "id": "ac-100.1",
                "parent": "ac-100",
                "title": "Atomic Lua sliding-bucket limiter core (limiter.py)",
                "status": "closed",
                "priority": 1,
                "issue_type": "task",
                "labels": ["backend", "redis", "local-basalt"],
                "project_id": "proj_demo_acme",
                "project_name": "Acme API",
                "updated_at": "2026-12-30T14:20:00Z",
                "created_at": "2026-12-28T18:30:00Z",
                "links": {"pr": "#410"},
            },
            {
                "id": "ac-100.2",
                "parent": "ac-100",
                "title": "Wire burst-limit middleware & /healthz exemption",
                "status": "in_progress",
                "priority": 1,
                "issue_type": "task",
                "labels": ["backend", "api"],
                "project_id": "proj_demo_acme",
                "project_name": "Acme API",
                "updated_at": "2026-12-30T15:10:00Z",
                "created_at": "2026-12-29T09:15:00Z",
                "links": {"pr": "#412"},
            },
            {
                "id": "ac-100.3",
                "parent": "ac-100",
                "title": "Parameterized Redis outage chaos & failover matrix",
                "status": "open",
                "priority": 1,
                "issue_type": "task",
                "labels": ["tests", "local-basalt"],
                "project_id": "proj_demo_acme",
                "project_name": "Acme API",
                "updated_at": "2026-12-30T13:55:00Z",
                "created_at": "2026-12-29T16:40:00Z",
            },
            {
                "id": "ac-100.4",
                "parent": "ac-100",
                "title": "Production Redis TTL cutover (60s -> 30s) & rollback gate",
                "status": "blocked",
                "priority": 1,
                "issue_type": "task",
                "labels": ["human-approval", "ops"],
                "project_id": "proj_demo_acme",
                "project_name": "Acme API",
                "updated_at": "2026-12-30T14:50:00Z",
                "created_at": "2026-12-30T10:00:00Z",
            },
        ],
        "proj_demo_harbor": [
            {
                "id": "hw-200",
                "title": "Initiative: Harbor Web Retry Backoff & Checkout Polish",
                "status": "in_progress",
                "priority": 1,
                "issue_type": "epic",
                "labels": ["initiative", "frontend"],
                "project_id": "proj_demo_harbor",
                "project_name": "Harbor Web",
                "updated_at": "2026-12-30T14:40:00Z",
                "created_at": "2026-12-29T10:00:00Z",
            },
            {
                "id": "hw-200.1",
                "parent": "hw-200",
                "title": "Align frontend exponential retry jitter with Retry-After header",
                "status": "in_progress",
                "priority": 1,
                "issue_type": "task",
                "labels": ["frontend", "reliability"],
                "project_id": "proj_demo_harbor",
                "project_name": "Harbor Web",
                "updated_at": "2026-12-30T14:35:00Z",
                "created_at": "2026-12-29T11:20:00Z",
            },
            {
                "id": "hw-200.2",
                "parent": "hw-200",
                "title": "Responsive Desktop/iPad/iOS visual regression sweep",
                "status": "open",
                "priority": 2,
                "issue_type": "task",
                "labels": ["ui", "playwright"],
                "project_id": "proj_demo_harbor",
                "project_name": "Harbor Web",
                "updated_at": "2026-12-30T12:15:00Z",
                "created_at": "2026-12-29T15:00:00Z",
            },
        ],
    }
    if project_id in by_project:
        beads = by_project[project_id]
    elif not project_id:
        beads = by_project["proj_demo_acme"] + by_project["proj_demo_harbor"]
    else:
        beads = []
    return {
        "ok": True,
        "available": True,
        "beads": beads,
        "issues": beads,
        "counts": {
            "total": len(beads),
            "open": sum(1 for b in beads if b["status"] == "open"),
            "in_progress": sum(1 for b in beads if b["status"] == "in_progress"),
            "blocked": sum(1 for b in beads if b["status"] == "blocked"),
            "closed": sum(1 for b in beads if b["status"] == "closed"),
        },
    }


def _install_demo_routes(page) -> None:
    """Keep static demo captures clean & richly populated with zero real data."""
    demo_queue = json.dumps(
        {
            "ok": True,
            "thread_id": "claude:demo-wolfe-main",
            "composer": [
                {
                    "id": "q_demo_01",
                    "text": "Run the full Redis failover regression suite after @theo finishes the patch",
                    "sender": "human",
                    "priority": "normal",
                    "status": "deferred",
                    "delivery_mode": "send_later",
                    "delivery_state": "held_send_later",
                    "delivery_label": "Held (Send Later)",
                    "created_at": "2026-12-30T15:10:00Z",
                }
            ],
            "callbacks": [],
            "items": [],
        }
    )

    def handle_beads(route) -> None:
        parsed = urllib.parse.urlparse(route.request.url)
        qs = urllib.parse.parse_qs(parsed.query)
        pid = (qs.get("project_id") or [""])[0]
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(_demo_beads_for_project(pid)),
        )

    page.route(
        "**/api/sessions/*/queue*",
        lambda route: route.fulfill(status=200, content_type="application/json", body=demo_queue),
    )
    page.route("**/api/beads*", handle_beads)


def _set_theme(page, theme: str) -> None:
    page.evaluate(
        """(t) => {
          localStorage.setItem('wolfeden_theme', t);
          localStorage.setItem('wolfeden_color_theme', 'default');
          localStorage.setItem('wolfeden_layout_mode', 'classic');
          localStorage.setItem('wolfeden_onboarding_dismissed', '1');
          document.documentElement.setAttribute('data-theme', t);
          document.documentElement.removeAttribute('data-color-theme');
          if (window.WolfeDenThemes && typeof window.WolfeDenThemes.applyColorTheme === 'function') {
            window.WolfeDenThemes.applyColorTheme('default');
          }
          if (typeof applyTheme === 'function') applyTheme(t);
        }""",
        theme,
    )
    page.wait_for_timeout(350)


def _stabilize(page, extra_ms: int = 450) -> None:
    page.evaluate(
        """() => {
          if (window.WolfeDenWave1 && typeof window.WolfeDenWave1.runSyncPass === 'function') window.WolfeDenWave1.runSyncPass();
          if (window.WolfeDenWave2 && typeof window.WolfeDenWave2.runSyncPass === 'function') window.WolfeDenWave2.runSyncPass();
          if (window.WolfeDenWave3 && typeof window.WolfeDenWave3.runSyncPass === 'function') window.WolfeDenWave3.runSyncPass();
          // Calm ONLY the exact leaf text node inside the small SSE status pill (never touch parent containers!)
          const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
          const hits = [];
          let n;
          while ((n = walker.nextNode())) {
            if (/^\\s*Reconnecting\\.?\\.?\\.?\\s*$/i.test(n.nodeValue || '')) hits.push(n);
          }
          for (const node of hits) {
            node.nodeValue = 'Live';
            const pill = node.parentElement;
            if (pill) {
              pill.style.color = 'var(--ok, #4ade80)';
              pill.style.borderColor = 'color-mix(in srgb, var(--ok, #4ade80) 35%, transparent)';
            }
          }
        }"""
    )
    page.wait_for_timeout(extra_ms)


def _open_demo_chat(page, base_url: str, theme: str) -> None:
    page.goto(base_url, wait_until="domcontentloaded", timeout=25000)
    page.wait_for_selector("#sessionList .session-item", timeout=15000)
    _set_theme(page, theme)
    page.evaluate(
        """() => {
          const items = Array.from(document.querySelectorAll('#sessionList .session-item'));
          const wolfe = items.find(el => (el.textContent || '').includes('Wolfe')) || items[0];
          if (wolfe) wolfe.click();
        }"""
    )
    page.wait_for_timeout(900)
    _stabilize(page, 500)


def _open_command_section(page, base_url: str, theme: str, route_hash: str, label_text: str) -> None:
    page.goto(f"{base_url}/{route_hash}", wait_until="domcontentloaded", timeout=25000)
    page.wait_for_selector("#sessionList", state="attached", timeout=15000)
    _set_theme(page, theme)
    page.wait_for_timeout(500)
    page.evaluate(
        """(lbl) => {
          const btns = Array.from(document.querySelectorAll('aside button, .sidebar button, .command-nav button, [data-cmd-tab], [data-command-tab], .cmd-item, .nav-item'));
          const match = btns.find(b => {
            const t = (b.textContent || '').trim();
            return t.startsWith(lbl) || t.includes(lbl + '\\n') || t === lbl;
          });
          if (match) match.click();
        }""",
        label_text,
    )
    page.wait_for_timeout(900)
    _stabilize(page, 500)


def capture_all() -> list[tuple[str, int]]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["WOLFE_DISABLE_READY_QUEUE_WATCHER"] = "1"
    env["WOLFE_DISABLE_BOOT_SWEEP"] = "1"
    env["PYTHONUTF8"] = "1"

    with tempfile.TemporaryDirectory(prefix="wolfeden-shots-", ignore_cleanup_errors=True) as tmpdir:
        proc = subprocess.Popen(
            [sys.executable, str(SERVER_PY), "--demo-data", "--host", "127.0.0.1", "--port", str(port)],
            cwd=tmpdir,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        results: list[tuple[str, int]] = []
        try:
            _wait_health(base_url)
            # Warm the demo usage cache once so Usage screenshots never catch SWR skeleton!
            try:
                urllib.request.urlopen(f"{base_url}/api/usage?window=7d", timeout=5).read()
            except Exception:
                pass
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    for theme in ("dark", "light"):
                        init_js = f"""
                        localStorage.setItem('wolfeden_theme', '{theme}');
                        localStorage.setItem('wolfeden_color_theme', 'default');
                        localStorage.setItem('wolfeden_layout_mode', 'classic');
                        localStorage.setItem('wolfeden_onboarding_dismissed', '1');
                        """

                        # 1. Desktop 1440x900 (1.5x Retina -> 2160x1350)
                        ctx = browser.new_context(
                            viewport={"width": 1440, "height": 900},
                            device_scale_factor=1.5,
                            color_scheme=theme,
                        )
                        page = ctx.new_page()
                        page.add_init_script(init_js)
                        _install_demo_routes(page)

                        # View A: Command / Chat
                        _open_demo_chat(page, base_url, theme)
                        out_chat = OUT_DIR / f"wolfeden-chat-{theme}.jpg"
                        page.screenshot(path=str(out_chat), type="jpeg", quality=82)
                        results.append((out_chat.name, out_chat.stat().st_size))

                        # View B: Command -> Tasks (Board view)
                        _open_command_section(page, base_url, theme, "#command/tasks", "Tasks")
                        page.evaluate(
                            """() => {
                              const boardBtn = Array.from(document.querySelectorAll('button')).find(b => (b.textContent || '').trim() === 'Board');
                              if (boardBtn) boardBtn.click();
                            }"""
                        )
                        page.wait_for_timeout(600)
                        _stabilize(page, 400)
                        out_tasks = OUT_DIR / f"wolfeden-tasks-{theme}.jpg"
                        page.screenshot(path=str(out_tasks), type="jpeg", quality=82)
                        results.append((out_tasks.name, out_tasks.stat().st_size))

                        # View C: Command -> Usage (wait until SWR skeleton clears and real metrics render!)
                        _open_command_section(page, base_url, theme, "#command/usage", "Usage")
                        try:
                            page.wait_for_function(
                                "() => !document.body.innerText.includes('SWR cache warming') && document.body.innerText.includes('85.4%')",
                                timeout=8000,
                            )
                        except Exception:
                            page.wait_for_timeout(1500)
                        _stabilize(page, 450)
                        out_fleet = OUT_DIR / f"wolfeden-fleet-{theme}.jpg"
                        page.screenshot(path=str(out_fleet), type="jpeg", quality=82)
                        results.append((out_fleet.name, out_fleet.stat().st_size))
                        ctx.close()

                        # 2. iPad 1024x768
                        ctx_ipad = browser.new_context(
                            viewport={"width": 1024, "height": 768},
                            device_scale_factor=1.5,
                            color_scheme=theme,
                        )
                        p_ipad = ctx_ipad.new_page()
                        p_ipad.add_init_script(init_js)
                        _install_demo_routes(p_ipad)
                        _open_demo_chat(p_ipad, base_url, theme)
                        out_ipad = OUT_DIR / f"wolfeden-ipad-{theme}.jpg"
                        p_ipad.screenshot(path=str(out_ipad), type="jpeg", quality=82)
                        results.append((out_ipad.name, out_ipad.stat().st_size))
                        ctx_ipad.close()

                        # 3. Mobile / iPhone 390x844
                        ctx_mob = browser.new_context(
                            viewport={"width": 390, "height": 844},
                            device_scale_factor=2,
                            color_scheme=theme,
                            is_mobile=True,
                            has_touch=True,
                        )
                        p_mob = ctx_mob.new_page()
                        p_mob.add_init_script(init_js)
                        _install_demo_routes(p_mob)
                        _open_demo_chat(p_mob, base_url, theme)
                        out_mob = OUT_DIR / f"wolfeden-mobile-{theme}.jpg"
                        p_mob.screenshot(path=str(out_mob), type="jpeg", quality=82)
                        results.append((out_mob.name, out_mob.stat().st_size))
                        ctx_mob.close()
                finally:
                    browser.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        return results


if __name__ == "__main__":
    captured = capture_all()
    for name, size in captured:
        print(f"CAPTURED {name}: {size // 1024} KB")
