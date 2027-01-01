"""Optional real-browser exercise using generated local files, with network limited to the test console."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from fast_transfer import local_jobs


def fixture(root, alias, count, mode, number, locks):
    folder = root / f"job{number}"
    entries = []
    state = []
    for i in range(count):
        content = (f"Test fixture {number}/{i}\n".encode() * 131072)[: (i + 5) * 65536]
        name = ("summary", "metadata", "part", "notes")[i % 4] + f"-{i + 1:02d}.tsv"
        url = "https://example.org/" + name
        entry = dict(
            name=name,
            url=url,
            size=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            source=dict(
                kind="https",
                access="public",
                record_url=url,
                version="example",
                checksum_origin="provided",
            ),
        )
        state.append(content)
        entries.append(entry)
    local_jobs.submit_manifest(
        folder, dict(schema_version=2, scope="local", files=entries), 1024**3, 120, label=alias
    )
    job = local_jobs.Job(folder)
    from fast_transfer.local_control import register

    register(job)
    if mode == "paused":
        job.control("pause")
    elif mode != "ready":
        for i, (entry, content) in enumerate(zip(entries, state)):
            file = folder / entry["name"]
            file.write_bytes(content if mode != "partial" or i != 1 else b"!" * len(content))
            file.chmod(0o600)
        assert job.execute("run")["state"] == ("partial" if mode == "partial" else "complete")
    if mode == "active":
        fd = locks.enter_context(local_jobs.directory(job.parts))
        fcntl.flock(fd, fcntl.LOCK_EX)
        with job.locked() as row:
            row.update(
                state="running",
                active=2,
                current_bytes=224000,
                checking=False,
                bytes_per_second=65536,
                results=row["results"][:2] + [None] * (count - 2),
            )
            local_jobs.save(job.path, row)
    return job


def run(args, root, locks):
    dest = args.screens.absolute()
    dest.mkdir(exist_ok=True, parents=True)
    env = dict(
        PATH="/usr/bin:/bin",
        HOME=str(root),
        XDG_STATE_HOME=str(root / "state"),
        LANG="C.UTF-8",
        TMPDIR=str(root),
    )
    os.environ["XDG_STATE_HOME"] = env["XDG_STATE_HOME"]
    jobs = [
        fixture(root, *config, n, locks)
        for n, config in enumerate(
            [
                ("实验记录归档", 6, "active"),
                ("参考数据 - 03", 4, "partial"),
                ("公开资料整理", 10, "ready"),
                ("质控报告备份", 5, "paused"),
                ("共享表格归档", 3, "complete"),
                ("图表与附件", 8, "complete"),
            ]
        )
    ]
    session = root / "session.json"
    server = subprocess.Popen(
        [
            args.client.absolute(),
            "web",
            "--session-file",
            session,
            "--json",
            "--allow-verify",
            "--allow-control",
            *(item for job in jobs for item in ("--job", job.id)),
        ],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    errors = []
    try:
        ready = json.loads(server.stdout.readline())
        assert ready["status"] == "listening", ready
        origin = ready["origin"]
        private = json.loads(session.read_text())["url"]
        assert private.startswith(origin + "/#")
        with sync_playwright() as playwright:
            browser = getattr(playwright, args.engine).launch(
                executable_path=args.browser,
                headless=True,
                args=[
                    "--disable-background-networking",
                    "--disable-default-apps",
                    "--disable-extensions",
                    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                ] if args.engine == "chromium" else [],
            )
            page = browser.new_page(
                viewport={"width": 1440, "height": 940}, locale="zh-CN", timezone_id="Asia/Shanghai"
            )

            def allow(route):
                origin_url = urlsplit(route.request.url)
                if (origin_url.scheme + "://" + origin_url.netloc) == origin:
                    route.continue_()
                else:
                    errors.append("external_request")
                    route.abort()

            page.route("**/*", allow)
            page.on("pageerror", lambda exc: errors.append(str(exc).replace(private, "[private]")))
            page.set_default_timeout(6500)
            page.goto(private)
            page.locator(".job").first.wait_for()
            assert "#" not in page.url
            assert page.locator(".job").count() == 6
            assert page.locator("#total").inner_text() == "6"
            page.locator("#auto").click()

            def select(index):
                page.locator('[data-job="' + jobs[index].id + '"]').click()
                page.locator("#detail .row-title").filter(
                    has_text=jobs[index].spec["label"]
                ).wait_for()

            select(0)
            page.locator("#detail .explain").filter(has_text="本文件预计还需").wait_for()
            assert "KiB/s" in page.locator("#detail .explain").inner_text()
            select(1)
            page.locator("#detail .problem").wait_for()
            for width, height in [(1440, 940), (1130, 840), (822, 1080), (390, 844), (320, 700)]:
                page.set_viewport_size({"width": width, "height": height})
                page.evaluate("window.scrollTo(0,0)")
                page.wait_for_timeout(180)
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
                    width
                )
                page.screenshot(path=dest / f"console-{width}.png", full_page=True)
            page.set_viewport_size({"width": 1440, "height": 940})
            page.locator("#issues").click()
            assert page.locator(".job").count() == 1
            page.locator(".tabs button").last.click()
            assert page.locator(".file").count() == 1
            page.locator("nav button").first.click()
            page.locator("#search").fill("共享表格")
            assert page.locator(".job").count() == 1
            page.locator("#search").fill("")
            select(4)
            (jobs[4].root / jobs[4].entries[1]["name"]).unlink()
            page.locator("[data-action=verify]").click()
            page.locator("#confirm-yes").click()
            page.locator("#detail .problem").filter(has_text="缺失").wait_for()
            assert "复验异常" in page.locator("#detail").inner_text()
            assert "2/3" in page.locator("#detail").inner_text()
            assert jobs[4].control("status")["state"] == "complete"
            select(5)
            assert "复验异常" not in page.locator("#detail").inner_text()
            select(4)
            page.locator("#refresh").click()
            page.locator("#refresh:enabled").wait_for()
            page.locator("#detail .problem").filter(has_text="缺失").wait_for()
            page.screenshot(path=dest / "verification.png", full_page=True)
            select(2)
            page.locator("[data-action=cancel]").click()
            page.keyboard.press("Escape")
            assert jobs[2].control("status")["state"] == "ready"
            page.locator("[data-action=pause]").click()
            page.locator("#confirm-yes").click()
            page.locator("#detail .chip").first.filter(has_text="已暂停").wait_for()
            assert jobs[2].control("status")["state"] == "paused"
            page.locator("#help-open").click()
            page.locator("#guide button").click()
            assert not page.locator("#guide").is_visible()
            page.reload()
            page.locator(".job").first.wait_for()
            assert page.locator(".job").count() == 6
            browser.close()
            assert not errors, errors
            print(
                f"{args.engine} passed: responsive 320..1440, aliases, filtering, persistent recheck, confirmation and reload."
            )
    finally:
        server.send_signal(signal.SIGINT)
        server.wait(timeout=8)
        assert server.returncode == 0
        assert not session.exists()
        assert not server.stderr.read()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--client", type=Path, required=True)
    p.add_argument("--engine", choices=("chromium", "firefox", "webkit"), default="chromium")
    p.add_argument("--browser", help="explicit executable or the selected Playwright installation")
    p.add_argument("--screens", type=Path, required=True)
    with tempfile.TemporaryDirectory() as workspace, contextlib.ExitStack() as locks:
        run(p.parse_args(), Path(workspace), locks)
