"""An offline, user-managed catalog of immutable, versioned v1 manifests."""

from contextlib import contextmanager, ExitStack
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from .local_jobs import (
    LOCAL_BYTES,
    InputProblem,
    assess_local,
    digest,
    directory,
    local_manifest,
    private,
)
from .local_report import source_metadata


NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
VERSION = r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}"
RECORD_BYTES = LOCAL_BYTES + 1024


def _name(value):
    if not isinstance(value, str) or not re.fullmatch(NAME, value):
        raise InputProblem("invalid_catalog_reference")
    return value.lower()


def _reference(value):
    if not isinstance(value, str):
        raise InputProblem("invalid_catalog_reference")
    name, sep, version = value.partition("@")
    name = _name(name)
    if not sep or not version:
        raise InputProblem("catalog_version_required")
    if not re.fullmatch(VERSION, version):
        raise InputProblem("invalid_catalog_reference")
    return name + "@" + version


@contextmanager
def _store(write=False):
    state = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not state.is_absolute():
        raise InputProblem("invalid_state_home", "manual_review")
    root = state / "fast-transfer" / "local-catalog"
    with ExitStack() as stack:
        try:
            if write:
                root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            stack.enter_context(directory(root.parent))
            if write:
                root.mkdir(mode=0o700, exist_ok=True)
            fd = stack.enter_context(directory(root))
            fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        except FileNotFoundError:
            if write:
                raise InputProblem("catalog_write_failed", "manual_review") from None
            yield None
            return
        except (OSError, InputProblem):
            raise InputProblem("unsafe_catalog", "manual_review") from None
        yield root, fd


def _encoded(reference, manifest):
    record = dict(
        schema_version=1, reference=reference, manifest_sha256=digest(manifest), manifest=manifest
    )
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _validate(manifest):
    # Local-only v2 link receipts do not carry v1 redistribution review.
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise InputProblem("invalid_catalog_manifest")
    assessment = assess_local(manifest)
    if assessment["status"] != "accepted":
        error = InputProblem("intake_" + assessment["status"], assessment["status"])
        error.intake_report = assessment
        raise error


def _read(fd, reference):
    """Validate ownership, canonical bytes, label binding and the current intake policy."""
    filename = reference + ".json"
    try:
        info = os.stat(filename, dir_fd=fd, follow_symlinks=False)
        private(info)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > RECORD_BYTES:
            raise ValueError
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(filename, flags, dir_fd=fd), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(info, opened) or info.st_ctime_ns != opened.st_ctime_ns:
                raise ValueError
            data = stream.read(RECORD_BYTES + 1)
        record = json.loads(data)
        manifest = record["manifest"]
        if len(data) != info.st_size or data != _encoded(reference, manifest):
            raise ValueError
        _validate(manifest)
        return manifest
    except FileNotFoundError:
        raise InputProblem("catalog_not_found") from None
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
        raise InputProblem("catalog_entry_invalid", "manual_review") from None


def lookup(reference):
    """Return a validated v1 manifest for exactly one pinned name@version."""
    reference = _reference(reference)
    with _store() as store:
        if store is None:
            raise InputProblem("catalog_not_found")
        return _read(store[1], reference)


def _summary(reference, manifest, status="available"):
    name, version = reference.split("@")
    return dict(
        reference=reference,
        name=name,
        version=version,
        status=status,
        total=len(manifest["files"]),
        total_bytes=sum(e["size"] for e in manifest["files"]),
        manifest_sha256=digest(manifest),
    )


def add(reference, path):
    reference = _reference(reference)
    path = Path(path)
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise InputProblem("invalid_catalog_manifest")
        manifest = local_manifest(path)
    except OSError:
        raise InputProblem("invalid_catalog_manifest") from None
    _validate(manifest)
    try:
        data = _encoded(reference, manifest)
    except UnicodeError:
        raise InputProblem("invalid_catalog_manifest") from None
    if len(data) > RECORD_BYTES:
        raise InputProblem("manifest_too_large")

    with _store(write=True) as (root, fd):
        try:
            with tempfile.NamedTemporaryFile(dir=root) as temp:
                temp.write(data)
                temp.flush()
                os.fsync(temp.fileno())
                # link(2) is an atomic create: a competing writer can never be replaced.
                os.link(temp.name, reference + ".json", dst_dir_fd=fd)
            os.fsync(fd)
        except FileExistsError:
            if _read(fd, reference) == manifest:
                raise InputProblem("catalog_version_exists") from None
            raise InputProblem("catalog_version_conflict") from None
        except OSError:
            raise InputProblem("catalog_write_failed", "manual_review") from None
    return dict(schema_version=1, **_summary(reference, manifest, "added"))


def listing(name=None):
    if name is not None:
        name = _name(name)
    items = []
    with _store() as store:
        if store is not None:
            fd = store[1]
            for filename in sorted(os.listdir(fd)):
                if not re.fullmatch(fr"{NAME}@{VERSION}\.json", filename):
                    continue
                ref = filename[:-5]
                if ref != _reference(ref) or (name and not ref.startswith(name + "@")):
                    continue
                try:
                    items.append(_summary(ref, _read(fd, ref)))
                except InputProblem as exc:
                    items.append(dict(reference=ref, status="unavailable", reason=exc.code))
    return dict(schema_version=1, status="listed", items=items)


def show(reference):
    if "@" not in reference:
        choices = listing(reference)
        if not choices["items"]:
            raise InputProblem("catalog_not_found")
        choices["status"] = "select_version"
        return choices
    reference = _reference(reference)
    manifest = lookup(reference)
    files = [
        dict(
            index=i,
            name=entry["name"],
            size=entry["size"],
            **source_metadata(entry),
        )
        for i, entry in enumerate(manifest["files"])
    ]
    return dict(schema_version=1, files=files, **_summary(reference, manifest))


def add_parser(sub, common):
    parser = sub.add_parser(
        "catalog", parents=[common], help="manage versioned local manifests offline"
    )
    commands = parser.add_subparsers(dest="action", required=True)
    insert = commands.add_parser("add", parents=[common], help="pin a reviewed local v1 manifest")
    insert.add_argument("reference", metavar="NAME@VERSION")
    insert.add_argument("manifest", metavar="MANIFEST", type=Path)
    items = commands.add_parser("list", parents=[common], help="list available local versions")
    items.add_argument("name", nargs="?", metavar="NAME")
    inspect = commands.add_parser("show", parents=[common], help="inspect versions or file checksums")
    inspect.add_argument("reference", metavar="NAME[@VERSION]")


def command(args, display, size):
    if args.action == "add":
        result = add(args.reference, args.manifest)
    elif args.action == "list":
        result = listing(args.name)
    else:
        result = show(args.reference)

    if display.json:
        print(json.dumps(result), flush=True)
        return 0
    lines = [display.title("Local catalog  /  " + result["status"].replace("_", " "))]
    for item in result.get("items", [result]):
        if item["status"] == "unavailable":
            lines.append(f"   {item['reference']}    unavailable    {item['reason']}")
        else:
            lines.append(
                f"   {item['reference']}    {item['total']} files    {size(item['total_bytes'])}"
            )
    if result.get("items") == []:
        lines.append(f"   Add a version with {display.program} catalog add NAME@VERSION MANIFEST")
    elif "items" in result:
        lines.append(f"   Choose an exact version with {display.program} catalog show NAME@VERSION")
    else:
        lines.append("   Manifest SHA-256    " + result["manifest_sha256"])
        for file in result.get("files", []):
            version = file["source_version"]
            if not version.isprintable():
                version = ascii(version)
            lines.append(f"   {file['name']}    {size(file['size'])}    {version}")
            for algorithm, checksum in file["source_checksums"].items():
                lines.append(f"       {algorithm}    {checksum}")
        lines.append(f"   Preview with {display.program} plan catalog:{result['reference']}")
    display.frame(lines)
    return 0
