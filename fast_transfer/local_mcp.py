"""Bounded MCP stdio adapter for indexed local jobs. No caller-supplied paths."""

import json
import re
import sys
from contextlib import suppress

from . import local_control
from .intake import InputProblem
from .local_jobs import directory

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18")
NAMESPACE = "io.modelcontextprotocol/"
VERSION_KEY = NAMESPACE + "protocolVersion"
CAPABILITIES_KEY = NAMESPACE + "clientCapabilities"
MAX_LINE = 64 * 1024
PAGE_SIZE = 25
FILE_PAGE = 100
JOB_ID = re.compile("[0-9a-f]{64}")
READ = {
    "list": "List registered jobs in ID order. Pass next_after as after for the next page.",
    "status": (
        "Read saved progress by full job ID. Use next_offset for more files. "
        "Only complete means all files passed."
    ),
}
VERIFY = {
    "verify": (
        "Rehash all files offline without changing the job. May take time. "
        "Returns totals and up to 100 failures."
    ),
}
CONTROL = {
    "pause": "Pause this job at its next checkpoint. Poll local_status until paused.",
    "cancel": "Cancel permanently and keep verified files. Poll local_status until cancelled.",
}
DOWNLOAD = {
    "run": "Start a ready job in the background. May download from its approved HTTPS sources.",
    "resume": "Resume a paused or interrupted job in the background. May download missing files.",
    "retry": "Recheck a finished job in the background. May download missing files.",
}
SUMMARY = (
    "schema_version",
    "job_id",
    "state",
    "completed",
    "total",
    "failed",
    "verified_bytes",
    "total_bytes",
    "active",
    "current_bytes",
    "bytes_per_second",
    "eta_seconds",
    "background",
    "interrupted_file",
    "mode",
    "recorded_state",
)
# Job metadata is private. Never forward a new CLI field, file name or free-form
# diagnostic just because it was added to a local snapshot.
FILE_REASONS = {
    "source_changed",
    "invalid_range_response",
    "invalid_range_checkpoint",
    "local_stage_conflict",
    "local_partial_changed",
    "ambiguous_response_framing",
    "content_length_mismatch",
    "disk_budget_exceeded",
    "dns_lookup_failed",
    "download_deadline",
    "file_budget_exceeded",
    "invalid_content_length",
    "invalid_redirect_location",
    "local_file_changed",
    "local_file_conflict",
    "local_file_missing",
    "local_io_or_network_failure",
    "local_read_failed",
    "nonpublic_dns_result",
    "redirect_location_missing",
    "redirect_loop",
    "source_access_denied",
    "source_checksum_mismatch",
    "source_http_status",
    "source_size_exceeded",
    "source_size_mismatch",
    "space_directory_changed",
    "space_path_unavailable",
    "too_many_redirects",
    "unexpected_content_encoding",
    "unsafe_local_file",
    "unsafe_local_job",
}
ACTION_ERRORS = {
    "job_busy",
    "invalid_job_transition",
    "job_not_pausable",
    "job_not_cancellable",
    "background_start_unknown",
    "worker_start_failed",
}


def add_parser(sub, common):
    parser = sub.add_parser(
        "mcp",
        parents=[common],
        allow_abbrev=False,
        help="serve indexed local jobs over MCP stdio (read-only by default)",
        description=(
            "Let your AI client launch this MCP stdio server. By default local_list and "
            "local_status can read all registered jobs. Get full IDs with local list --json."
        ),
        epilog=(
            "Each --allow-* option requires --job. Extra tools require confirm=true. "
            "The server waits silently for JSON-RPC, one line per request. Close stdin to exit."
        ),
    )
    parser.add_argument(
        "--job",
        action="append",
        default=[],
        metavar="FULL_ID",
        help="restrict all tools to this full 64-character local job ID (repeatable)",
    )
    parser.add_argument(
        "--allow-verify",
        action="store_true",
        help="allow offline file verification for --job IDs only",
    )
    parser.add_argument(
        "--allow-control",
        action="store_true",
        help="allow pause and permanent cancellation for --job IDs only",
    )
    parser.add_argument(
        "--allow-download",
        action="store_true",
        help="allow background run, resume and retry for --job IDs only (may use HTTPS)",
    )


def valid_id(value):
    return isinstance(value, str) and JOB_ID.fullmatch(value) is not None


def tool(action, description):
    identifier = {
        "type": "string",
        "pattern": "^[0-9a-f]{64}$",
        "maxLength": 64,
        "description": "Full job ID from local_list, without @.",
    }
    properties = {"after": identifier} if action == "list" else {"job_id": identifier}
    if action == "status":
        properties["offset"] = {"type": "integer", "minimum": 0, "default": 0}
        properties["failed_only"] = {"type": "boolean", "default": False}
    if action not in READ:
        properties["confirm"] = {
            "type": "boolean",
            "const": True,
            "description": "Set true only after explicit approval for this operation and job.",
        }
    return {
        "name": "local_" + action,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
            "required": [key for key in ("job_id", "confirm") if key in properties],
        },
        "annotations": {
            "readOnlyHint": action in READ or action in VERIFY,
            "destructiveHint": action == "cancel",
            "idempotentHint": action not in DOWNLOAD,
            "openWorldHint": action in DOWNLOAD,
        },
    }


def snapshot(row, *, offset=0, failed_only=False):
    result = {key: row[key] for key in SUMMARY if key in row}
    if "files" in row:
        rows = row["files"]
        if failed_only:
            rows = [item for item in rows if item["phase"] == "failed"]
            result["failed_only"] = True
        if len(rows) > offset + FILE_PAGE:
            if row.get("mode") == "verify":
                result["truncated"] = True
            else:
                result["next_offset"] = offset + FILE_PAGE
        result["files"] = []
        for item in rows[offset : offset + FILE_PAGE]:
            file = {k: item[k] for k in ("index", "size", "phase")}
            if "reason" in item:
                reason = item["reason"]
                file["reason"] = reason if reason in FILE_REASONS else "file_failed"
            result["files"].append(file)
    return result


def failure(reason):
    return {"status": "manual_review", "reason": reason}


def encoded(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


class RpcError(Exception):
    def __init__(self, code, message, **data):
        self.error = {"code": code, "message": message}
        if data:
            self.error["data"] = data


def require_params(condition):
    if not condition:
        raise RpcError(-32602, "Invalid params")


class Server:
    def __init__(self, jobs, *, control=False, download=False, verify=False):
        from .cli import VERSION

        self.info = {"name": "fast-transfer", "version": VERSION}
        self.jobs = frozenset(jobs)
        if not all(map(valid_id, self.jobs)) or (not self.jobs and (control or download or verify)):
            raise ValueError("invalid_job_scope")
        actions = dict(READ)
        if verify:
            actions.update(VERIFY)
        if control:
            actions.update(CONTROL)
        if download:
            actions.update(DOWNLOAD)
        self.tools = {"local_" + key: tool(key, desc) for key, desc in actions.items()}
        self.legacy = None
        self.ready = False

    def list_jobs(self, arguments):
        if "after" in arguments and not valid_id(arguments["after"]):
            return failure("invalid_job_id")
        if self.jobs:
            # Check the registry without listing out-of-scope IDs. A missing
            # index is empty, but an unsafe one is a registry-wide error.
            with suppress(FileNotFoundError), directory(local_control.index_root()):
                pass
            keys = sorted(self.jobs)
        else:
            keys = local_control.registered_ids()
        after = arguments.get("after", "")
        keys = [key for key in keys if key > after]
        # Filter *before* opening any job directories, including for scoped listings.
        data = local_control.overview(keys[:PAGE_SIZE])
        result = {
            "schema_version": data["schema_version"],
            "jobs": list(map(snapshot, data["jobs"])),
        }
        if len(keys) > PAGE_SIZE:
            result["next_after"] = keys[PAGE_SIZE - 1]
        return result

    def invoke(self, action, arguments):
        if action == "list":
            return self.list_jobs(arguments)
        key = arguments.get("job_id")
        if not valid_id(key):
            return failure("invalid_job_id")
        if self.jobs and key not in self.jobs:
            return failure("job_unavailable")
        if action not in READ and arguments.get("confirm") is not True:
            return failure("confirmation_required")
        offset = arguments.get("offset", 0)
        failed_only = arguments.get("failed_only", False)
        if type(offset) is not int or offset < 0 or type(failed_only) is not bool:
            return failure("invalid_page")
        job = local_control.indexed(key)
        if action not in READ:
            # Never act on a job that local_status cannot inspect. In particular,
            # resolving the index alone does not validate all display metadata.
            job.control("status")
        if action in VERIFY:
            from .local_report import verify

            return snapshot(verify(job), failed_only=True)
        if action in DOWNLOAD:
            return snapshot(local_control.background(job, action))
        return snapshot(job.control(action), offset=offset, failed_only=failed_only)

    def call(self, params):
        name = params.get("name")
        arguments = params.get("arguments", {})
        require_params(not params.keys() - {"name", "arguments", "_meta"})
        require_params(isinstance(name, str) and isinstance(arguments, dict))
        if name not in self.tools:
            raise RpcError(-32602, "Unknown tool")
        try:
            if arguments.keys() - self.tools[name]["inputSchema"]["properties"].keys():
                data = failure("unexpected_arguments")
            else:
                data = self.invoke(name.removeprefix("local_"), arguments)
        except (OSError, ValueError, OverflowError, RecursionError) as exc:
            if name == "local_list":
                data = failure("registry_unavailable")
            elif isinstance(exc, InputProblem) and exc.code in ACTION_ERRORS:
                data = failure(exc.code)
            else:
                data = failure("job_unavailable")
        return {
            "content": [{"type": "text", "text": encoded(data)}],
            "structuredContent": data,
            "isError": "reason" in data,
        }

    def request(self, method, params):
        # A modern message is self-contained, even when the same process also
        # serves a handshake-based client. Never inherit permissions from _meta.
        require_params(isinstance(params, dict) and isinstance(params.get("_meta", {}), dict))
        meta = params.get("_meta", {})
        modern = VERSION_KEY in meta or CAPABILITIES_KEY in meta
        capabilities = {"tools": {"listChanged": False}}
        if modern:
            version = meta.get(VERSION_KEY)
            require_params(
                isinstance(version, str) and isinstance(meta.get(CAPABILITIES_KEY), dict)
            )
            if version != MODERN:
                require_params(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version))
                raise RpcError(
                    -32022,
                    "Unsupported protocol version",
                    supported=[MODERN, *LEGACY],
                    requested=version,
                )
        elif method == "initialize":
            if self.legacy:
                raise RpcError(-32600, "Already initialized")
            version = params.get("protocolVersion")
            client = params.get("clientInfo")
            require_params(isinstance(version, str) and version and isinstance(client, dict))
            require_params(all(isinstance(client.get(k), str) for k in ("name", "version")))
            require_params(isinstance(params.get("capabilities"), dict))
            self.legacy = version if version in LEGACY else LEGACY[0]
            return {
                "protocolVersion": self.legacy,
                "capabilities": capabilities,
                "serverInfo": self.info,
            }
        elif method == "ping":
            return {}
        elif not self.ready:
            raise RpcError(-32602, "Initialize first or include MCP request metadata")

        if method == "server/discover" and modern:
            require_params(not params.keys() - {"_meta"})
            result = {"supportedVersions": [MODERN, *LEGACY], "capabilities": capabilities}
        elif method == "tools/list":
            require_params(not params.keys() - {"_meta"})
            result = {"tools": list(self.tools.values())}
        elif method == "tools/call":
            result = self.call(params)
        else:
            raise RpcError(-32601, "Method not found")
        if modern:
            result.update(resultType="complete", _meta={NAMESPACE + "serverInfo": self.info})
        return result

    def dispatch(self, message):
        if (
            not isinstance(message, dict)
            or message.get("jsonrpc") != "2.0"
            or not isinstance(message.get("method"), str)
            or message.keys() - {"jsonrpc", "method", "id", "params"}
        ):
            raise RpcError(-32600, "Invalid request")
        method = message["method"]
        params = message.get("params", {})
        if "id" not in message:
            # A notification never invokes a tool. Cancelling an RPC is not an
            # authorization to cancel a persistent job.
            if method == "notifications/initialized" and self.legacy and isinstance(params, dict):
                self.ready = True
            return None
        if type(message["id"]) not in (str, int):
            raise RpcError(-32600, "Invalid request ID")
        return self.request(method, params)


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate_key")
    return obj


def invalid_constant(_):
    raise ValueError("non_json_number")


def serve(server, reader, writer):
    while line := reader.readline(MAX_LINE + 1):
        response = {"jsonrpc": "2.0", "id": None}
        try:
            if len(line) > MAX_LINE or not line.endswith(b"\n"):
                while line and not line.endswith(b"\n"):
                    line = reader.readline(MAX_LINE + 1)
                raise RpcError(-32600, "Invalid stdio frame")
            try:
                message = json.loads(
                    line.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid_constant
                )
            except (ValueError, OverflowError, RecursionError):
                raise RpcError(-32700, "Parse error") from None
            if isinstance(message, dict) and type(message.get("id")) in (str, int):
                response["id"] = message["id"]
            result = server.dispatch(message)
            if result is None:
                continue
            response["result"] = result
        except RpcError as exc:
            response["error"] = exc.error
        except Exception:  # noqa: BLE001 - keep all private failures inside the RPC boundary
            response["error"] = {"code": -32603, "message": "Internal error"}
        writer.write(encoded(response).encode("utf-8") + b"\n")
        writer.flush()


def command(args, display, size):
    try:
        server = Server(
            [key.removeprefix("@") for key in args.job],
            control=args.allow_control,
            download=args.allow_download,
            verify=args.allow_verify,
        )
    except ValueError:
        if display.json:
            error = {"schema_version": 1, "status": "rejected", "reason": "invalid_job_scope"}
            print(encoded(error), file=sys.stderr)
            return 2
        reason = (
            "Invalid --job. Use 64 lowercase hexadecimal characters."
            if args.job
            else "Each --allow-* option requires at least one --job FULL_ID."
        )
        print(reason + " Get full IDs with local list --json.", file=sys.stderr)
        return 2
    try:
        serve(server, sys.stdin.buffer, sys.stdout.buffer)
    except OSError:
        return 2
    return 0
