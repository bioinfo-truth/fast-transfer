"""Read-only status for the isolated relay. Never opens a transfer client."""

import json
import re
import subprocess
from ft_environment import receiver


def inspect_delivery(n, source, prefix):
    name = source["url"].split("/")[-1]
    if (
        prefix not in ("bd-", "r2-", "auto-")
        or not re.fullmatch("[0-9a-f]{32}", n)
        or not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,119}", name)
    ):
        raise ValueError("path")
    target, hostname, user, root = receiver()
    path = root + "/deliveries/" + prefix + n + "/" + name
    cmd = (
        f'test "$(hostname -s)" = {hostname} && test "$(id -un)" = {user} && test ! -L '
        + path.rsplit("/", 1)[0]
        + " && test -f "
        + path
        + " && test ! -L "
        + path
        + ' && stat -c "%s %a %U" '
        + path
        + " && sha256sum "
        + path
    )
    try:
        result = subprocess.run(
            [
                "ssh",
                "-n",
                "-oBatchMode=yes",
                "-oConnectTimeout=8",
                "-oStrictHostKeyChecking=yes",
                "-oClearAllForwardings=yes",
                target,
                cmd,
            ],
            capture_output=True,
            timeout=100 + source["size"] // 10000000,
        )
    except (OSError, subprocess.TimeoutExpired):
        return dict(path=path, state="unavailable")
    if result.returncode:
        return dict(
            path=path,
            state="unavailable" if result.returncode == 255 else "missing-or-unsafe",
        )
    ok = result.stdout.decode().split() == [
        str(source["size"]),
        "600",
        user,
        source["sha256"],
        path,
    ]
    return dict(path=path, state="verified" if ok else "mismatch")


def status(root, label, catalog):
    if not re.fullmatch("[a-z][a-z0-9-]{1,31}", label):
        raise ValueError("label")
    f = root / (label + ".json")
    if f.is_symlink():
        raise ValueError("symlink")
    if not f.exists():
        return dict(label=label, state="no-receipt")
    raw = f.read_bytes()
    d = json.loads(raw)
    sample = next(k for k, v in catalog.items() if v == d["source"])
    events = [e["event"] for e in d["events"]]
    needed = ["put-start", "target-verified"]
    if sample:
        needed.extend(["bridge-start", "committed", "bd-verified", "bd-absent"])
    needed.append("complete")
    seq = iter(events)
    complete = all(k in seq for k in needed) and events[-1] == "complete"
    out = dict(
        label=label,
        last=events[-1],
        sample=sample or "9110",
        size=d["source"]["size"],
        sha256=d["source"]["sha256"],
        state="incomplete",
        cleanup_recorded=complete,
    )
    if "target-verified" in events:
        out["direct"] = inspect_delivery(d["n"], d["source"], "r2-")
    if sample and "bd-verified" in events:
        out["baidu"] = inspect_delivery(d["n"], d["source"], "bd-")
    if f.read_bytes() != raw:
        out["state"] = "changed-during-check"
    elif complete:
        out["state"] = (
            "verified"
            if all(
                out[k]["state"] == "verified"
                for k in (["direct", "baidu"] if sample else ["direct"])
            )
            else "verification-failed"
        )
    elif "complete" in events:
        out["state"] = "inconsistent"
    return out
