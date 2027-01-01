"""Read-only ENA file reports. Parsing metadata never starts a transfer."""

from datetime import date, datetime, timezone
import http.client
import json
import re
import time
from urllib.parse import urlencode

from .intake import InputProblem, load_manifest, public_url, safe_name
from .safe_http import PinnedHTTPSConnection, public_addresses

API_HOST = "www.ebi.ac.uk"
API_PATH = "/ena/portal/api/filereport"
RECORD_ROOT = "https://www.ebi.ac.uk/ena/browser/view/"
DATA_HOST = "ftp.sra.ebi.ac.uk"
LIMIT = 16 * 1024**2
FIELDS = (
    "study_accession",
    "secondary_study_accession",
    "sample_accession",
    "secondary_sample_accession",
    "run_accession",
    "experiment_accession",
    "library_layout",
    "library_strategy",
    "instrument_platform",
    "sample_title",
    "sample_alias",
    "first_public",
    "last_updated",
    "fastq_ftp",
    "fastq_bytes",
    "fastq_md5",
    "sra_ftp",
    "sra_bytes",
    "sra_md5",
)
ID_FIELDS = FIELDS[:6]
ACCESSION = re.compile(r"(?:[SED]R[RPXS]|PRJ(?:NA|EB|DB)|SAM[NED](?:A|G)?)[0-9]{1,18}")
RUN = re.compile(r"[SED]RR[0-9]{1,18}")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def identifier(value):
    if not isinstance(value, str) or not value.isascii() or not ACCESSION.fullmatch(value.upper()):
        raise InputProblem("invalid_accession")
    return value.upper()


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InputProblem("duplicate_json_key")
    return result


def file_report(accession, *, timeout=30):
    """Only this fixed, verified HTTPS endpoint receives a generated query."""
    accession = identifier(accession)
    query = urlencode(
        dict(
            accession=accession, result="read_run", fields=",".join(FIELDS), format="json", limit=0
        )
    )
    deadline = time.monotonic() + timeout
    conn = response = None
    try:
        address = public_addresses(API_HOST)[0]
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        conn = PinnedHTTPSConnection(API_HOST, address, min(remaining, 15))
        conn.request(
            "GET",
            API_PATH + "?" + query,
            headers={
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "User-Agent": "fast-transfer/0.5 (metadata)",
            },
        )
        response = conn.getresponse()
        if response.status in (401, 403):
            raise InputProblem("ena_access_denied", "manual_review")
        if response.status == 429:
            raise InputProblem("ena_rate_limited", "manual_review")
        if response.status != 200:
            raise InputProblem("ena_unavailable", "manual_review")
        lengths = response.headers.get_all("Content-Length", [])
        if (
            len(lengths) > 1
            or (
                lengths
                and (
                    not re.fullmatch("[0-9]{1,12}", lengths[0])
                    or response.getheader("Transfer-Encoding")
                )
            )
            or response.getheader("Content-Encoding", "identity").lower() != "identity"
        ):
            raise InputProblem("invalid_ena_response")
        if lengths and int(lengths[0]) > LIMIT:
            raise InputProblem("ena_report_too_large", "manual_review")
        data = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            if conn.sock:
                conn.sock.settimeout(min(remaining, 15))
            chunk = response.read1(min(65536, LIMIT + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > LIMIT:
                raise InputProblem("ena_report_too_large", "manual_review")
        if lengths and int(lengths[0]) != len(data):
            raise InputProblem("ena_response_incomplete", "manual_review")
        return json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique)
    except InputProblem:
        raise
    except (ValueError, RecursionError):
        raise InputProblem("invalid_ena_response", "manual_review") from None
    except TimeoutError:
        raise InputProblem("ena_timeout", "manual_review") from None
    except (OSError, http.client.HTTPException):
        raise InputProblem("ena_unavailable", "manual_review") from None
    finally:
        if response is not None:
            response.close()
        if conn is not None:
            conn.close()


def _date(value):
    try:
        return date.fromisoformat(value) if re.fullmatch(r"\d{4}-\d\d-\d\d", value) else None
    except ValueError:
        return None


def _access(row):
    states = {row[k].lower() for k in ("status", "access", "access_status")}
    controlled = row["controlled_access"].lower()
    if states & {"private", "controlled", "restricted"} or controlled in ("true", "yes", "1"):
        return "controlled"
    public = _date(row.get("first_public", ""))
    if (
        not states <= {"", "public"}
        or controlled not in ("", "false", "no", "0")
        or not public
        or public > datetime.now(timezone.utc).date()
    ):
        return "unknown"
    return "public"


def _file_url(raw, run, kind):
    # Bare FTP host/path strings in the ENA report are fetched over HTTPS.
    if "://" not in raw:
        raw = "https://" + raw
    if raw.startswith("ftp://"):
        raw = "https://" + raw[6:]
    parsed = public_url(raw)
    components = parsed.path.split("/")
    if (
        parsed.netloc != DATA_HOST
        or not parsed.path.startswith("/vol1/")
        or any(not re.fullmatch("[A-Za-z0-9][A-Za-z0-9._-]*", part) for part in components[1:])
    ):
        raise InputProblem("invalid_ena_file_url")
    if kind == "fastq" and (not parsed.path.startswith("/vol1/fastq/") or components[-2] != run):
        raise InputProblem("ena_directory_mismatch")
    if kind == "sra" and not parsed.path.startswith("/vol1/sra/"):
        raise InputProblem("ena_directory_mismatch")
    name = safe_name(components[-1])
    pattern = r"(?:_[0-9]+)?\.fastq\.gz" if kind == "fastq" else r"\.sra"
    if not re.fullmatch(re.escape(run) + pattern, name):
        raise InputProblem("ena_filename_mismatch")
    return raw, name


def _entries(row, kind):
    columns = [row.get(f"{kind}_{field}", "").split(";") for field in ("ftp", "bytes", "md5")]
    if len(set(map(len, columns))) != 1 or any(not v for col in columns for v in col):
        raise InputProblem(f"incomplete_{kind}_columns")
    run = row["run_accession"]
    if (
        kind == "fastq"
        and row.get("library_layout", "").upper() == "PAIRED"
        and len(columns[0]) < 2
    ):
        raise InputProblem("paired_files_incomplete")
    source = dict(
        kind="ena",
        access="public",
        record_url=RECORD_ROOT + run,
        version=row.get("last_updated") or row["first_public"],
        checksum_origin="ena_file_report",
        study_accession=row["study_accession"],
        sample_accession=row["sample_accession"],
        run_accession=run,
        file_type=kind,
    )
    result = []
    for path, size, checksum in zip(*columns):
        url, name = _file_url(path, run, kind)
        if not re.fullmatch("[1-9][0-9]{0,17}", size):
            raise InputProblem("invalid_ena_size")
        if not re.fullmatch("[a-fA-F0-9]{32}", checksum):
            raise InputProblem("invalid_ena_md5")
        result.append(dict(url=url, name=name, size=int(size), md5=checksum.lower(), source=source))
    names = {e["name"] for e in result}
    if len(names) != len(result):
        raise InputProblem("duplicate_filename")
    if kind == "fastq":
        layout = row["library_layout"].upper()
        if layout == "PAIRED":
            if not {run + "_1.fastq.gz", run + "_2.fastq.gz"} <= names:
                raise InputProblem("paired_files_incomplete")
        elif layout == "SINGLE":
            if len(names) != 1:
                raise InputProblem("single_layout_mismatch")
        else:
            raise InputProblem("library_layout_unknown")
    return result


def _row(raw, accession):
    if not isinstance(raw, dict):
        raise InputProblem("invalid_ena_row")
    row = {}
    for key in (*FIELDS, "access", "access_status", "status", "controlled_access"):
        value = raw.get(key)
        if key == "controlled_access" and type(value) is bool:
            value = "true" if value else "false"
        value = "" if value is None else value
        if (
            not isinstance(value, str)
            or len(value) > 65536
            or any(not c.isprintable() for c in value)
        ):
            raise InputProblem("invalid_ena_field")
        row[key] = value.strip()
    if not RUN.fullmatch(row["run_accession"]):
        raise InputProblem("invalid_run_accession")
    if accession not in (row[k] for k in ID_FIELDS):
        raise InputProblem("ena_accession_mismatch")
    patterns = (
        r"(?:PRJ(?:NA|EB|DB)|[SED]RP)",
        r"(?:PRJ(?:NA|EB|DB)|[SED]RP)",
        r"(?:SAM[NED](?:A|G)?|[SED]RS)",
        r"(?:SAM[NED](?:A|G)?|[SED]RS)",
        r"[SED]RR",
        r"[SED]RX",
    )
    if any(
        row[k] and not re.fullmatch(pattern + r"[0-9]{1,18}", row[k])
        for k, pattern in zip(ID_FIELDS, patterns)
    ):
        raise InputProblem("invalid_ena_identifier")
    return row


def resolve(accession, *, report=None, metadata_only=False):
    """Normalize one run, experiment, sample or project, retaining any missing rows."""
    accession = identifier(accession)
    rows = file_report(accession) if report is None else load_manifest(report, max_bytes=LIMIT)
    return parse(
        rows, accession, metadata_only=metadata_only, origin="api" if report is None else "file"
    )


def parse(rows, accession, *, metadata_only=False, origin="file"):
    accession = identifier(accession)
    if not isinstance(rows, list) or len(rows) > 100000:
        raise InputProblem("invalid_ena_response")
    files, records, issues, seen = [], [], [], set()
    if not rows:
        issues.append(dict(reason="no_public_records", access="unknown"))
    for index, raw in enumerate(rows):
        record = dict(index=index, access="unknown", files=[])
        records.append(record)
        try:
            row = _row(raw, accession)
            run = row["run_accession"]
            access = _access(row)
            record.update(run_accession=run, access=access)
            if run in seen:
                raise InputProblem("duplicate_run")
            seen.add(run)
            if access != "public":
                raise InputProblem(
                    "controlled_access_not_supported"
                    if access == "controlled"
                    else "public_access_unconfirmed"
                )
            record.update({key: row[key] or None for key in FIELDS[:13]})
            if not row["study_accession"] or not row["sample_accession"]:
                raise InputProblem("incomplete_sample_mapping")
            if row["last_updated"] and not _date(row["last_updated"]):
                raise InputProblem("invalid_source_date")
            if metadata_only:
                continue
            if not any(row["fastq_" + k] for k in ("ftp", "bytes", "md5")):
                if row["sra_ftp"]:
                    record["archive_candidates"] = _entries(row, "sra")
                    raise InputProblem("sra_conversion_required")
                raise InputProblem("fastq_availability_unknown")
            entries = _entries(row, "fastq")
            record["files"] = [e["name"] for e in entries]
            files.extend(entries)
        except InputProblem as exc:
            record["reason"] = exc.code
            issues.append(
                dict(
                    index=index,
                    run_accession=record.get("run_accession"),
                    access=record["access"],
                    reason=exc.code,
                )
            )
    return dict(
        kind="ena",
        accession=accession,
        retrieved_at=now(),
        origin=origin,
        records=records,
        issues=issues,
        manifest=dict(schema_version=2, scope="local", files=files),
    )
