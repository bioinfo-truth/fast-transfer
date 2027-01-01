"""Check a fresh client ZIP using an already installed MCP TypeScript SDK v1.

Run with Python -ISB. Linux libseccomp is required. Supply trusted local Node
and SDK installations. There is no installer, package lookup or network fallback.
"""

import argparse
import ctypes
import errno
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

CLIENT = r"""
import assert from "node:assert/strict";
import {join} from "node:path";
import {pathToFileURL} from "node:url";

const [sdk, tool, ready, demo, unavailable] = process.argv.slice(2);
const load = name => import(pathToFileURL(join(sdk, "dist", "esm", "client", name + ".js")).href);
const {Client} = await load("index");
const {StdioClientTransport} = await load("stdio");
let calls = 0;
for (const scoped of [false, true]) {
  const extra = scoped ? ["--job", ready, "--job", demo, "--allow-control", "--allow-verify"] : [];
  const transport = new StdioClientTransport({
    command: tool, args: ["mcp", ...extra], stderr: "pipe", env: process.env,
  });
  const client = new Client({name: "offline-acceptance", version: "1"});
  let stderr = "";
  transport.stderr.on("data", data => stderr += data.toString());
  const call = async (name, args = {}, error = undefined) => {
    const result = await client.callTool({name, arguments: args});
    assert.ok(!/PRIVATE|offline\.invalid|https?:\/\/|\.txt|\/tmp\/|sha256|md5|label/i.test(JSON.stringify(result)));
    assert.deepEqual(result.structuredContent, JSON.parse(result.content[0].text));
    assert.equal(result.isError, error !== undefined);
    assert.equal(result.structuredContent.reason, error);
    calls += 1;
    return result.structuredContent;
  };
  try {
    await client.connect(transport);
    assert.equal(client.getServerVersion().name, "fast-transfer");
    const names = (await client.listTools()).tools.map(t => t.name);
    const expected = ["local_list", "local_status"];
    if (scoped) expected.push("local_verify", "local_pause", "local_cancel");
    assert.deepEqual(names.sort(), expected.sort());
    const [list, initial, saved] = await Promise.all([
      call("local_list"),
      call("local_status", {job_id: ready}),
      call("local_status", {job_id: demo}),
    ]);
    assert.equal(initial.state, "ready");
    assert.equal(saved.state, "complete");
    assert.equal(list.jobs.length, scoped ? 2 : 3);
    await call("local_status", {job_id: ready.slice(0, 12)}, "invalid_job_id");
    await call("local_status", {job_id: unavailable}, "job_unavailable");
    if (!scoped) {
      assert.equal(list.jobs.find(j => j.job_id === unavailable).state, "unavailable");
      continue;
    }
    assert.ok(!list.jobs.some(j => j.job_id === unavailable));
    const report = await call("local_verify", {job_id: demo, confirm: true});
    assert.equal(report.recorded_state, "complete");
    assert.equal(report.state, "partial");
    assert.equal(report.failed, 1);
    assert.equal(report.files[0].reason, "local_file_conflict");
    await call("local_cancel", {job_id: ready, confirm: false}, "confirmation_required");
    assert.equal((await call("local_status", {job_id: ready})).state, "ready");
    for (const [name, state] of [["local_pause", "paused"], ["local_cancel", "cancelled"]]) {
      assert.equal((await call(name, {job_id: ready, confirm: true})).state, state);
      assert.equal((await call("local_status", {job_id: ready})).state, state);
    }
  } finally {
    await client.close();
    assert.equal(stderr, "");
  }
}
console.log(JSON.stringify({status:"passed", sessions:2, calls}));
"""


def disable_network():
    # Node uses local socketpair() for stdio. Deny socket creation, Internet
    # transport and listeners in this process and all SDK/CLI descendants.
    lib = ctypes.CDLL("libseccomp.so.2", use_errno=True)
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    ctx = lib.seccomp_init(0x7FFF0000)
    if not ctx:
        raise SystemExit("seccomp_init_failed")
    try:
        for name in b"socket connect bind listen accept accept4 sendto sendmsg sendmmsg recvfrom recvmsg recvmmsg".split():
            number = lib.seccomp_syscall_resolve_name(name)
            if number >= 0 and lib.seccomp_rule_add(ctx, 0x50000 | errno.EPERM, number, 0):
                raise SystemExit("seccomp_rule_failed")
        if lib.seccomp_load(ctx):
            raise SystemExit("seccomp_load_failed")
    finally:
        lib.seccomp_release(ctx)
    try:
        with socket.socket():
            raise SystemExit("network_guard_missing")
    except OSError as exc:
        if exc.errno != errno.EPERM:
            raise


def check(root, node, sdk, tool):
    home = root / "home"
    home.mkdir()
    env = {
        "PATH": os.defpath,
        "HOME": str(home),
        "XDG_STATE_HOME": str(root / "state"),
        "XDG_CONFIG_HOME": str(home / "config"),
        "TMPDIR": str(root),
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    def run(*args, source=None):
        step = "sdk_stdio" if source else "build" if args[0] == sys.executable else args[1]
        try:
            result = subprocess.run(
                list(map(str, args)),
                cwd=root,
                env=env,
                input=source or "",
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise SystemExit(f"{step}_unavailable_or_timed_out") from None
        if result.returncode or result.stderr:
            # Keep captured SDK diagnostics and fixture paths private.
            raise SystemExit(f"{step}_failed (exit {result.returncode})")
        return result.stdout

    if tool is None:
        tool = root / "ft"
        run(sys.executable, "-ISB", ROOT / "scripts/build-client.py", "--output", tool)

    def job(*args):
        return json.loads(run(tool, *args, "--json"))["job_id"]

    data = b"synthetic\n"
    ready = job(
        "get",
        "https://example.invalid/PRIVATE.txt",
        "--label",
        "PRIVATE job",
        "--sha256",
        hashlib.sha256(data).hexdigest(),
        "--size",
        len(data),
        "-o",
        "pending",
        "--submit-only",
    )
    (root / "pending" / "PRIVATE.txt").write_bytes(data)
    demo = job("demo", "--local", "-o", "demo")
    (root / "demo" / "hello.txt").write_bytes(b"edited")
    stale = job("demo", "--local", "-o", "stale")
    (root / "stale").rename(root / "moved")
    return json.loads(
        run(node, "--input-type=module", "-", sdk, tool, ready, demo, stale, source=CLIENT)
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sdk", required=True, type=Path, help="local @modelcontextprotocol/sdk root"
    )
    parser.add_argument("--node", type=Path, default=shutil.which("node"), help="Node executable")
    parser.add_argument("--client", type=Path, help="trusted executable to test instead of building a zipapp")
    args = parser.parse_args()
    if not sys.flags.isolated or not sys.flags.no_site:
        parser.error("use python3 -ISB")
    if not args.node:
        parser.error("specify --node")
    try:
        sdk = args.sdk.resolve(strict=True)
        node = args.node.resolve(strict=True)
        tool = args.client.resolve(strict=True) if args.client else None
        package = json.loads((sdk / "package.json").read_bytes())
    except (ValueError, OSError):
        parser.error("check the local Node executable, SDK directory and optional client")
    if (
        not isinstance(package, dict)
        or package.get("name") != "@modelcontextprotocol/sdk"
        or not isinstance(package.get("version"), str)
        or not package["version"].startswith("1.")
        or not (sdk / "dist" / "esm" / "client" / "stdio.js").is_file()
    ):
        parser.error("expected a local TypeScript SDK v1 installation")
    os.environ.clear()
    os.umask(0o077)
    disable_network()
    with tempfile.TemporaryDirectory(prefix="ft-mcp-check-", dir="/tmp") as tmp:
        result = check(Path(tmp), node, sdk, tool)
    print(json.dumps({**result, "sdk_version": package["version"]}))


if __name__ == "__main__":
    main()
