"""Bounded routing among explicitly supplied public URLs for one pinned file."""

import concurrent.futures
import http.client
import math
import os
import socket
import time
from urllib.parse import urlsplit

from . import download, segments
from .intake import InputProblem, load_manifest, public_url
from .local_jobs import TransferProgress, digest, read, require, save
from .safe_http import SourceHTTPStatus

DEFAULT = dict(connections=3, chunk_bytes=4 * 1024**2, retries=2, route="auto", mirrors={})
EXPIRES = 6 * 3600
TRANSIENT = {"dns_lookup_failed", "source_size_mismatch"}
RESET = {
    "local_partial_changed",
    "source_changed",
    "source_checksum_mismatch",
    "invalid_range_response",
}
ALTERNATE = {
    "source_size_exceeded",
    "content_length_mismatch",
    "invalid_range_response",
    "source_checksum_mismatch",
}


def add_options(parser):
    parser.add_argument(
        "--mirror",
        action="append",
        default=[],
        metavar="HTTPS_URL",
        help="authorized equivalent URL, one-file jobs only (up to 3)",
    )
    parser.add_argument(
        "--mirrors", metavar="FILE", help="JSON object mapping filenames to mirror URL arrays"
    )
    parser.add_argument(
        "--route",
        default="auto",
        choices=("auto", "primary", "mirror-1", "mirror-2", "mirror-3"),
        help="pin one source or compare authorized URLs",
    )
    parser.add_argument(
        "--connections",
        type=int,
        default=DEFAULT["connections"],
        help="parallel HTTPS ranges per large file (1..8)",
    )
    parser.add_argument(
        "--chunk-bytes",
        type=int,
        default=DEFAULT["chunk_bytes"],
        help="checkpoint size, 64 KiB to 16 MiB",
    )
    parser.add_argument(
        "--retries", type=int, default=DEFAULT["retries"], help="extra attempts per file, 0..5"
    )


def configuration(args, entries):
    if args.mirror and (len(entries) != 1 or args.mirrors):
        raise InputProblem("mirror_mapping_required")
    mirrors = load_manifest(args.mirrors) if args.mirrors else {}
    if args.mirror:
        mirrors = {entries[0]["name"]: args.mirror}
    config = dict(
        connections=args.connections,
        chunk_bytes=args.chunk_bytes,
        retries=args.retries,
        route=args.route,
        mirrors=mirrors,
    )
    validate(config, entries)
    return config


def validate(config, entries):
    require(isinstance(config, dict) and config.keys() == DEFAULT.keys(), "invalid_route_config")
    for key, low, high in (
        ("connections", 1, 8),
        ("chunk_bytes", 65536, 16 * 1024**2),
        ("retries", 0, 5),
    ):
        require(type(config[key]) is int and low <= config[key] <= high, "invalid_route_config")
    route = config["route"]
    require(
        route in ("auto", "primary", "mirror-1", "mirror-2", "mirror-3"), "invalid_route_config"
    )
    mirrors = config["mirrors"]
    names = {e["name"]: e["url"] for e in entries}
    require(isinstance(mirrors, dict) and mirrors.keys() <= names.keys(), "invalid_mirror_mapping")
    for name, values in mirrors.items():
        require(isinstance(values, list) and 1 <= len(values) <= 3, "invalid_mirror_mapping")
        for url in values:
            public_url(url)
        require(len(set(values + [names[name]])) == len(values) + 1, "duplicate_mirror")
    if route.startswith("mirror-"):
        require(
            all(len(mirrors.get(name, [])) >= int(route[-1]) for name in names),
            "mirror_unavailable",
        )


def _key(url):
    return digest(urlsplit(url).netloc.lower())


def _history(job):
    path = job.meta / "source-history.json"
    try:
        data = read(path)
    except (OSError, ValueError, RecursionError, OverflowError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        k: v
        for k, v in data.items()
        if isinstance(v, dict)
        and type(v.get("at")) is int
        and 0 <= time.time() - v["at"] <= EXPIRES
        and type(v.get("bps")) is int
        and 0 < v["bps"] < 2**60
    }


def _rank(job, entry, urls, deadline):
    """Compare recent observed throughput and small range timings, excluding failed probes last."""
    if len(urls) == 1 or entry["size"] <= 1024**2:
        return list(enumerate(urls))
    history = _history(job)
    scores = {}
    until = min(deadline, time.monotonic() + 5)
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(urls)) as pool:
        checks = {
            pool.submit(segments.sample, url, entry["size"], until): (idx, url)
            for idx, url in enumerate(urls)
        }
        for future, (idx, url) in checks.items():
            previous = history.get(_key(url))
            try:
                n, sec = future.result()
                rate = n / sec
                if previous:
                    rate = (rate + previous["bps"] * 2) / 3
                scores[idx] = sec + max(0, entry["size"] - n) / rate
            except (InputProblem, OSError, http.client.HTTPException, segments.NoRanges):
                scores[idx] = math.inf
    return sorted(enumerate(urls), key=lambda candidate: scores[candidate[0]])


def _transient(exc):
    if isinstance(exc, SourceHTTPStatus):
        return (
            exc.http_status in (408, 425, 429, 500, 502, 503, 504) and exc.retry_after is not None
        )
    if isinstance(exc, InputProblem):
        return exc.code in TRANSIENT
    return isinstance(
        exc,
        (
            TimeoutError,
            ConnectionError,
            socket.gaierror,
            http.client.IncompleteRead,
            http.client.RemoteDisconnected,
        ),
    )


def _wait(duration, deadline, progress, offset):
    end = time.monotonic() + duration
    if end >= deadline:
        raise InputProblem("download_deadline", "manual_review")
    while (left := end - time.monotonic()) > 0:
        time.sleep(min(0.25, left))
        progress(offset)


def transfer(job, entry, stage, progress):
    config = job.spec["transfer"]
    urls = [entry["url"], *config["mirrors"].get(entry["name"], [])]
    route = config["route"]
    deadline = time.monotonic() + job.spec["timeout"]
    chunk = config["chunk_bytes"]
    large = entry["size"] >= chunk * 2
    mark = segments.marker(job, entry)
    if route == "auto":
        if os.path.lexists(mark):
            prior = segments._note(job, entry)["source"]
            order = sorted(enumerate(urls), key=lambda pair: digest(pair[1]) != prior)
        else:
            order = _rank(job, entry, urls, deadline)
    else:
        selected = 0 if route == "primary" else int(route[-1])
        order = [(selected, urls[selected])]
    for attempt in range(config["retries"] + 1):
        index, url = order[attempt % len(order)]
        started = time.monotonic()
        result = None
        measured = TransferProgress(entry["size"], progress)
        try:
            if large:
                try:
                    result = segments.transfer(
                        job,
                        entry,
                        url,
                        deadline,
                        measured,
                        chunk=chunk,
                        connections=config["connections"],
                    )
                except segments.NoRanges:
                    pass
            if result is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise InputProblem("download_deadline", "manual_review")
                result = download.download_verified(
                    entry,
                    stage,
                    job.spec["max_file_bytes"],
                    timeout=remaining,
                    progress=measured,
                    local_only=job.spec["manifest"]["schema_version"] == 2,
                    transport_url=url,
                )
        except (InputProblem, OSError, http.client.HTTPException) as exc:
            code = getattr(exc, "code", "")
            if code in RESET and os.path.lexists(mark):
                segments.recover(job, entry)
            alternative = len(order) > 1 and (
                code in ALTERNATE or isinstance(exc, SourceHTTPStatus) and exc.http_status == 404
            )
            if attempt >= config["retries"] or not (alternative or _transient(exc)):
                raise
            delay = max(0.25 * 2**attempt, getattr(exc, "retry_after", 0) or 0)
            if delay > 15 or delay + time.monotonic() >= deadline:
                raise
            offset = segments._note(job, entry)["offset"] if os.path.lexists(mark) else 0
            _wait(delay, deadline, progress, offset)
            continue
        elapsed = max(time.monotonic() - started, 0.001)
        received = entry["size"] - result.get("resumed_bytes", 0)
        if len(urls) > 1 and received >= 65536:
            history = _history(job)
            history[_key(url)] = dict(at=int(time.time()), bps=int(received / elapsed))
            try:
                save(job.meta / "source-history.json", history)
            except (OSError, ValueError):
                pass
        label = "primary" if index == 0 else f"mirror-{index}"
        return result, dict(
            route=label,
            attempts=attempt + 1,
            resumed_bytes=result.get("resumed_bytes", 0),
            elapsed_ms=max(1, int(1000 * (time.monotonic() - (deadline - job.spec["timeout"])))),
        )
    raise InputProblem("download_deadline", "manual_review")
