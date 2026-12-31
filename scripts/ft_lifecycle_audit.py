"""Operator-only, read-only evidence for preapproved 1-byte lifecycle probes.

The caller supplies a pinned, non-retrying SDK client, independent probe budget
and trusted creation receipts. Never creates, deletes or aborts anything.
"""

from datetime import datetime
from email.utils import formatdate, parsedate_to_datetime
import hashlib
import json
import re

from ft_public_worker import InputProblem, require

ROLES = ("window", "legacy", "control")
INTERVAL = 72 * 3600


def digest(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def http_date(text):
    require(type(text) is str and len(text) == 29, "probe-date")
    try:
        dt = parsedate_to_datetime(text)
        require(dt.tzinfo and formatdate(dt.timestamp(), usegmt=True) == text, "probe-date")
        return int(dt.timestamp())
    except (ValueError, OverflowError, OSError, TypeError):
        raise InputProblem("probe-date") from None


def stamp(value):
    require(isinstance(value, datetime) and value.utcoffset() is not None, "probe-time")
    return value.timestamp()


def scopes(plan):
    """Use a tiny, distinct subprefix outside the ordinary order key grammar."""
    run = plan["run"]
    require(
        type(run) is str
        and re.fullmatch("[a-f0-9]{32}", run)
        and set(plan["samples"]) == set(ROLES),
        "probe-scope",
    )
    out = {}
    for role in ROLES:
        row = plan["samples"][role]
        prefix = row["prefix"]
        require(
            type(prefix) is str
            and re.fullmatch(r"[a-zA-Z0-9_/-]{1,256}", prefix)
            and not prefix.startswith("/")
            and "//" not in prefix
            and all(not prefix.startswith(p) and not p.startswith(prefix) for p in out)
            and all(
                type(row[k]) is str and row[k] for k in ("upload_id", "object_etag", "part_etag")
            )
            and (
                row["rule"] is None
                if role == "control"
                else type(row["rule"]) is str and row["rule"]
            ),
            "probe-scope",
        )
        out[prefix] = prefix + "lifecycle-probe-" + run + "/"
    return out


def observe(client, bucket, plan, *, approved_sha256, charge, baseline=None, baseline_sha256=None):
    """Run one pass. charge(a=..., b=...) must reserve and debit before every read."""
    require(plan["bucket"] == bucket and digest(plan) == approved_sha256, "probe-approval")
    prefixes = scopes(plan)
    following = baseline is not None
    if following:
        require(
            digest(baseline) == baseline_sha256
            and baseline["state"] == "baseline"
            and baseline["plan_sha256"] == approved_sha256
            and baseline["check_after"] >= baseline["end"] + INTERVAL,
            "probe-baseline",
        )
    else:
        require(baseline_sha256 is None, "probe-baseline")
    times = []
    evidence = {}
    deadlines = []

    def read(method, *, missing=(), **params):
        is_head = method == "head_object"
        require(charge(a=int(not is_head), b=int(is_head)) is True, "probe-budget")
        try:
            response = getattr(client, method)(Bucket=bucket, **params)
        except Exception as exc:
            response = getattr(exc, "response", None)
            if not (
                missing
                and isinstance(response, dict)
                and response.get("Error", {}).get("Code") in missing
                and response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404
            ):
                raise InputProblem("probe-read-unconfirmed") from None
            absent = True
        else:
            require(response["ResponseMetadata"]["HTTPStatusCode"] == 200, "probe-read-unconfirmed")
            absent = False
        date = http_date(response["ResponseMetadata"]["HTTPHeaders"]["date"])
        if following:
            require(date >= baseline["check_after"], "probe-too-early")
        times.append(date)
        return None if absent else response

    for role in ROLES:
        row = plan["samples"][role]
        prefix = prefixes[row["prefix"]]
        key, partial = prefix + "object", prefix + "multipart"
        absent = following and role != "control"
        objects = read("list_objects_v2", Prefix=prefix)
        uploads = read("list_multipart_uploads", Prefix=prefix)
        for page, field in ((objects, "Contents"), (uploads, "Uploads")):
            require(
                page.get("IsTruncated") is False
                and page.get("Prefix") == prefix
                and page.get("Bucket" if field == "Uploads" else "Name") == bucket
                and page.get("CommonPrefixes", []) == []
                and type(page.get(field, [])) is list
                and len(page.get(field, [])) == int(not absent)
                and not any(
                    page.get(k)
                    for k in ("NextContinuationToken", "NextKeyMarker", "NextUploadIdMarker")
                ),
                "probe-inventory",
            )
        if "KeyCount" in objects:
            require(
                type(objects["KeyCount"]) is int and objects["KeyCount"] == int(not absent),
                "probe-inventory",
            )
        head = read("head_object", Key=key, missing=("404", "NoSuchKey") if absent else ())
        uid = row["upload_id"]
        parts = read(
            "list_parts", Key=partial, UploadId=uid, missing=("NoSuchUpload",) if absent else ()
        )
        if absent:
            require(head is None and parts is None, "probe-still-present")
            evidence[role] = "absent"
            continue

        obj, upload = objects["Contents"][0], uploads["Uploads"][0]
        modified = stamp(obj["LastModified"])
        created = stamp(upload["Initiated"])
        require(
            obj["Key"] == key
            and upload["Key"] == partial
            and type(upload["UploadId"]) is str
            and upload["UploadId"]
            and upload["StorageClass"] == head.get("StorageClass", "STANDARD") == "STANDARD"
            and obj["ETag"] == head["ETag"] == row["object_etag"]
            and type(obj["Size"]) is type(head["ContentLength"]) is int
            and obj["Size"] == head["ContentLength"] == 1
            and head["Metadata"].get("probe") == plan["run"]
            and int(stamp(head["LastModified"])) == int(modified),
            "probe-object",
        )
        expiration = head.get("Expiration")
        headers = head["ResponseMetadata"]["HTTPHeaders"]
        require(headers.get("x-amz-expiration", expiration) == expiration, "probe-rule")
        if role == "control":
            require(expiration is None, "probe-control-rule")
        else:
            match = re.fullmatch(r'expiry-date="([^"]+)",\s*rule-id="([^"]+)"', expiration or "")
            require(match and match[2] == row["rule"], "probe-rule")
            deadline = http_date(match[1])
            require(
                deadline == int(modified) + INTERVAL and deadline > max(times), "probe-deadline"
            )
            deadlines.append(deadline)

        def one_part(reply, handle):
            require(
                reply.get("Key") == partial
                and reply.get("UploadId") == handle
                and reply.get("Bucket", bucket) == bucket
                and reply.get("IsTruncated") is False
                and type(reply.get("Parts")) is list
                and len(reply["Parts"]) == 1,
                "probe-upload",
            )
            part = reply["Parts"][0]
            require(
                type(part["PartNumber"]) is type(part["Size"]) is int
                and part["PartNumber"] == part["Size"] == 1
                and part["ETag"] == row["part_etag"],
                "probe-part",
            )
            return stamp(part["LastModified"])

        written = one_part(parts, uid)
        alias = upload["UploadId"]
        if alias != uid:
            require(
                one_part(read("list_parts", Key=partial, UploadId=alias), alias) == written
                and one_part(read("list_parts", Key=partial, UploadId=uid), uid) == written,
                "probe-alias",
            )
        require(
            0 < created <= written < min(times) + 1 and 0 < modified < min(times) + 1, "probe-time"
        )
        evidence[role] = digest([key, partial, modified, created, written, uid, expiration])

    result = dict(plan_sha256=approved_sha256, start=min(times), end=max(times), evidence=evidence)
    if following:
        require(evidence["control"] == baseline["evidence"]["control"], "probe-control-changed")
        return dict(
            result,
            state="absence-observed",
            baseline_sha256=baseline_sha256,
            natural_expiry_verified=False,
        )
    return dict(result, state="baseline", check_after=max(*deadlines, max(times) + INTERVAL))
