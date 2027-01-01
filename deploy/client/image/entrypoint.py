"""Run the packaged client in the foreground of a one-shot container."""

import json
import os
import sys
import tempfile
from pathlib import Path


def reject(reason, hint, *, stdio=False):
    if "--json" in sys.argv[1:]:
        verb = next((a for a in sys.argv[1:] if a not in ("--json", "--no-color", "--version")), "")
        print(json.dumps({"schema_version": 1, "status": "rejected", "reason": reason}),
              file=sys.stderr if stdio or verb == "mcp" else sys.stdout)
    else:
        print(hint, file=sys.stderr)
    return 2


def main():
    if os.geteuid() == 0 or os.getegid() == 0:
        return reject("container_non_root_required", "Set FT_UID and FT_GID to non-root host IDs.")
    os.umask(0o077)
    app = str(Path(__file__).with_name("fast-transfer"))
    sys.path.insert(0, app)
    sys.argv[0] = app
    from fast_transfer import cli, ena
    from fast_transfer.intake import InputProblem

    # Reuse the CLI parser to handle short forms and flag ordering consistently.
    try:
        args = cli.parser().parse_args()
    except InputProblem:
        return reject("invalid_arguments", "Check fast-transfer COMMAND --help.")

    if getattr(args, "background", False) or getattr(args, "allow_download", False):
        return reject(
            "container_foreground_required",
            "Use a foreground transfer without -b or MCP download tools.",
            stdio=args.command == "mcp",
        )
    network = False
    if args.command == "local":
        if args.action in ("run", "resume", "retry"):
            network = True
        elif args.action == "tui":
            if not args.once:
                return reject("container_foreground_required", "Use local tui --once here.")
        elif args.action not in (
            "submit",
            "register",
            "label",
            "deliveries",
            "list",
            "status",
            "pause",
            "cancel",
            "verify",
            "report",
        ):
            return reject("container_command_unsupported", "Use local --help for local commands.")
    elif args.command in ("plan", "get"):
        # Resolving an accession can contact ENA even when no data files are requested.
        live_lookup = not args.ena_report and ena.ACCESSION.fullmatch(args.input.upper())
        network = args.probe or live_lookup or (
            args.command == "get" and not args.submit_only and not args.metadata_only
        )
    elif args.command not in (None, "check", "doctor", "demo", "mcp", "catalog"):
        return reject("container_command_unsupported", "Use get or local for indexed jobs.")
    if network and os.getenv("FT_CONTAINER_DOWNLOAD") != "1":
        return reject(
            "container_download_disabled",
            "Review the sources, then opt in with compose.download.yaml.",
        )
    if args.command == "demo" and args.local and args.output is None:
        # /tmp is a small noexec tmpfs. Give the transient demo the same
        # space checks as an ordinary job without leaving an indexed task.
        tempfile.tempdir = os.getcwd()
    return cli.main()


if __name__ == "__main__":
    sys.exit(main())
