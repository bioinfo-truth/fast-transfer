"""Exercise a trusted local client across three browser engines, CLI and stdio MCP."""

import argparse
import contextlib
import hashlib
import http.client
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


def read_message(proc):
    if not select.select([proc.stdout], [], [], 15)[0]:
        raise RuntimeError("local response timed out")
    return json.loads(proc.stdout.readline())


def check(ft, engines, root):
    (root / "home").mkdir()
    env = dict(
        PATH=os.defpath,
        HOME=str(root / "home"),
        XDG_STATE_HOME=str(root / "state"),
        TMPDIR=str(root),
        LANG="C.UTF-8",
    )

    def run(*args, code=0):
        cmd = subprocess.run(
            [ft, *args, "--json"],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert cmd.returncode == code and not cmd.stderr, (args[0], cmd.returncode)
        return json.loads(cmd.stdout)

    demo = run("demo", "--local", "-o", "practice")["job_id"]
    ready = run(
        "get",
        "https://example.invalid/offline.txt",
        "--sha256",
        hashlib.sha256(b"offline").hexdigest(),
        "--size",
        "7",
        "--submit-only",
        "-o",
        "unstarted",
    )["job_id"]
    args = ["--job", ready, "--job", demo, "--allow-control", "--allow-verify"]
    session = root / "session.json"

    @contextlib.contextmanager
    def web(port=0):
        p = subprocess.Popen(
            [ft, "web", "--json", "--session-file", session, "--port", str(port), *args],
            env=env,
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            row = read_message(p)
            assert row["status"] == "listening" and "#" not in row["origin"]
            yield json.loads(session.read_text())["url"]
        finally:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
            try:
                assert p.wait(12) == 0 and not p.stderr.read() and not session.exists()
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                raise

    m = subprocess.Popen(
        [ft, "mcp", *args],
        env=env,
        cwd=root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    counter = 0

    def rpc(method, params, notify=False):
        nonlocal counter
        counter += 1
        msg = dict(jsonrpc="2.0", method=method, params=params)
        if not notify:
            msg["id"] = counter
        m.stdin.write(json.dumps(msg) + "\n")
        m.stdin.flush()
        if not notify:
            result = read_message(m)
            assert result["id"] == counter and "error" not in result
            return result["result"]

    def tool(action, key):
        args = dict(job_id=key)
        if action != "status":
            args.update(confirm=True)
        res = rpc("tools/call", dict(name="local_" + action, arguments=args))
        assert not res.get("isError")
        return res["structuredContent"]["state"]

    try:
        rpc(
            "initialize",
            dict(
                protocolVersion="2025-11-25", clientInfo=dict(name="smoke", version="1"), capabilities={}
            ),
        )
        rpc("notifications/initialized", {}, True)
        with web() as url, sync_playwright() as pw:
            pages = []
            errors = []

            def route(r):
                if r.request.url.startswith(url.split("#")[0]):
                    r.continue_()
                else:
                    errors.append("unexpected_net")
                    r.abort()

            for engine, exe in engines:
                b = getattr(pw, engine).launch(
                    headless=True,
                    executable_path=exe,
                    args=[
                        "--disable-background-networking",
                        "--disable-default-apps",
                        "--disable-extensions",
                    ]
                    if engine == "chromium"
                    else [],
                )
                pg = b.new_page()
                pg.route("**/*", route)
                pg.on("pageerror", lambda e: errors.append("page_error"))
                pg.set_default_timeout(8000)
                pg.goto(url)
                pg.locator(".job").first.wait_for()
                assert pg.locator(".job").count() == 2 and "#" not in pg.url
                pg.locator("#auto").click()
                pg.locator('[data-job="' + ready + '"]').click()
                pages.append(pg)
            print("PASS three controllers", flush=True)
            # Freeze the visible revision in an open confirmation. A pause
            # from a second client must invalidate the pending cancellation.
            pages[0].locator("[data-action=cancel]").click()
            assert tool("pause", ready) == "paused"
            with pages[0].expect_response("**/api/action") as response:
                pages[0].locator("#confirm-yes").click()
            assert response.value.status == 409 and response.value.json()["reason"] == "stale_job"
            assert run("status", "@" + ready)["state"] == "paused"
            for pg in pages:
                pg.locator("#refresh").click()
                pg.locator('[data-job="' + ready + '"]').filter(has_text="已暂停").wait_for()
            print("PASS stale cancel blocked and pause seen on all three pages", flush=True)
            # Session-local rechecks can disagree with the last task run.
            # Track a real file removal and repair across all three views.
            (root / "practice" / "hello.txt").unlink()
            assert run("verify", "practice", "--problems-only", code=2)["failed"] == 1
            assert tool("verify", demo) == "partial"
            pg = pages[1]
            pg.locator('[data-job="' + demo + '"]').click()
            pg.locator("[data-action=verify]").click()
            pg.locator("#confirm-yes").click()
            pg.locator("#detail .problem").filter(has_text="缺失").wait_for()
            for p in pages:
                p.locator("#refresh").click()
                p.locator('[data-job="' + demo + '"]').click()
                p.locator("#detail .problem").filter(has_text="缺失").wait_for()
            assert tool("status", demo) == "complete"
            (root / "practice" / "hello.txt").write_bytes(b"hello\n")
            pg = pages[2]
            pg.locator("[data-action=verify]").click()
            pg.locator("#confirm-yes").click()
            pg.locator("#detail .problem").wait_for(state="hidden")
            assert tool("verify", demo) == "complete"
            assert run("verify", "practice")["state"] == "complete"
            for page in pages:
                page.locator("#refresh").click()
                page.locator("#refresh:enabled").wait_for()
                page.locator("#detail .problem").wait_for(state="hidden")
                assert "复验异常" not in page.locator("#detail").inner_text()
            assert not errors
            print("PASS shared verify and repair across CLI MCP browser", flush=True)
            for p in pages:
                p.context.browser.close()
        old = urlsplit(url)
        with web(old.port) as fresh:
            assert url != fresh and old.port == urlsplit(fresh).port
            conn = http.client.HTTPConnection(old.hostname, old.port, timeout=3)
            conn.request("GET", "/api/jobs", headers={"Authorization": "Bearer " + old.fragment})
            r = conn.getresponse()
            assert r.status in (401, 403)
            conn.close()
            assert tool("status", ready) == "paused"
            print("PASS restart rejects old session, paused state retained", flush=True)
    finally:
        m.stdin.close()
        try:
            assert m.wait(10) == 0 and not m.stderr.read()
        except subprocess.TimeoutExpired:
            m.kill()
            m.wait()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", required=True, type=Path)
    names = ("chromium", "firefox", "webkit")
    for name in names:
        parser.add_argument(
            "--" + name, type=Path, help="optional path to Playwright browser executable"
        )
    args = parser.parse_args()
    if not sys.flags.isolated or not __debug__:
        parser.error("use python3 -IB without optimization")
    os.umask(0o077)
    engines = [
        (name, str(getattr(args, name).absolute()) if getattr(args, name) else None) for name in names
    ]
    try:
        with tempfile.TemporaryDirectory(prefix="ft-cross-") as tmp:
            check(args.client.absolute(), engines, Path(tmp))
    except Exception as exc:
        # Browser diagnostics can contain the full private URL.
        raise SystemExit(f"check failed ({type(exc).__name__}) after the last reported step") from None


if __name__ == "__main__":
    main()
