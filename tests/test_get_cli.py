"""Exercise plan → get → local reports using synthetic records and text-only responses."""

from contextlib import redirect_stderr, redirect_stdout
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fast_transfer import cli
from test_safe_download import Response


ROOT = Path(__file__).resolve().parents[1]
PROJECT = "PRJEB000000"
LINK = "https://example.invalid/public/table.txt"
TEXT = b"Public notes, batch 0001\n"
SHA = hashlib.sha256(TEXT).hexdigest()


def record(n, *, paired=False):
    run = f"ERR{n:06}"
    names = [f"{run}{suffix}.fastq.gz" for suffix in (("_1", "_2") if paired else ("",))]
    # File extensions are only labels. All content in these tests is ordinary text.
    bodies = {name: f"Notes for table {n}, part {i}\n".encode() for i, name in enumerate(names)}
    prefix = f"ftp.sra.ebi.ac.uk/vol1/fastq/ERR000/{run}/"
    return dict(
        study_accession="ERP000000",
        secondary_study_accession=PROJECT,
        sample_accession=f"ERS{n:06}",
        run_accession=run,
        library_layout="PAIRED" if paired else "SINGLE",
        sample_title="SYNTHETIC_PRIVATE_TITLE",
        sample_alias="=1+2",
        first_public="2020-01-01",
        last_updated="2020-02-01",
        fastq_ftp=";".join(prefix + name for name in names),
        fastq_md5=";".join(hashlib.md5(body).hexdigest() for body in bodies.values()),
        fastq_bytes=";".join(str(len(body)) for body in bodies.values()),
    ), bodies


class GetCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "batch"
        self.single, first = record(1)
        self.pair, second = record(2, paired=True)
        self.bodies = {**first, **second, "table.txt": TEXT}
        self.rows = self.write("records.json", [self.single, self.pair])
        self.calls = []
        self.link = [LINK, "--size", len(TEXT), "--sha256", SHA, "--source-version", "edition-1"]
        for guard in (
            patch.dict(os.environ, HOME=str(self.root), XDG_STATE_HOME=str(self.root / "state")),
            patch("fast_transfer.space.shutil.disk_usage", return_value=MagicMock(free=20 * 1024**3)),
            patch("fast_transfer.download.open_public", side_effect=self.fetch),
            patch("fast_transfer.ena.file_report", side_effect=AssertionError("unexpected API call")),
            patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS lookup")),
            patch("socket.create_connection", side_effect=AssertionError("unexpected socket")),
            patch("fast_transfer.client.request", side_effect=AssertionError("unexpected order")),
        ):
            guard.start()
            self.addCleanup(guard.stop)

    def write(self, filename, obj):
        path = self.root / filename
        path.write_text(json.dumps(obj))
        return path

    def fetch(self, url, deadline):
        self.assertTrue(url.startswith("https://"))
        name = url.rsplit("/", 1)[1]
        self.calls.append(name)
        return Response(self.bodies[name]), MagicMock(), 0

    def invoke(self, *args, code=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = cli.main(list(map(str, args)))
        text = stdout.getvalue()
        self.assertEqual(result, code, (text, stderr.getvalue()))
        self.assertEqual(stderr.getvalue(), "")
        self.assertNotIn("DO_NOT_ECHO", text)
        self.assertNotIn("\033", text)
        return text

    def json(self, *args, code=0):
        text = self.invoke(*args, "--json", code=code)
        self.assertEqual(len(text.splitlines()), 1)
        if args[0] != "plan" and "--metadata-only" not in args:
            for private in ("https://", "SYNTHETIC_PRIVATE_TITLE", "PRIVATE_NOTE", str(self.root)):
                self.assertNotIn(private, text)
        return json.loads(text)

    def test_packaged_client_discovery_and_offline_preview(self):
        tool = self.root / "ft"
        subprocess.run(
            [sys.executable, "-ISB", ROOT / "scripts/build-client.py", "--output", tool],
            cwd=self.root, check=True, capture_output=True, timeout=15,
        )

        def command(*args):
            return subprocess.check_output([tool, *args], cwd=self.root, timeout=15, text=True)

        commands = json.loads(command("--json"))["commands"]
        self.assertTrue({"plan", "get", "catalog", "local"} <= set(commands))
        self.assertIn("--ena-report", command("plan", "--help"))
        self.assertIn("--submit-only", command("get", "--help"))
        self.assertIn("--metadata-only", command("get", "--help"))
        plan = json.loads(command("--json", "plan", PROJECT, "--ena-report", self.rows))
        self.assertEqual((plan["record_count"], plan["total"]), (2, 3))
        self.assertFalse((self.root / "state").exists())

    def test_submit_one_paired_id_without_starting_a_worker(self):
        self.write("records.json", [self.pair])
        job = self.json(
            "get", "err000002", "--ena-report", self.rows, "--submit-only", "-o", self.output
        )
        self.assertEqual((job["state"], job["total"], job["completed"]), ("ready", 2, 0))
        handle = "@" + job["job_id"][:8]
        self.assertEqual(self.json("local", "status", handle), job)
        self.assertEqual([f["phase"] for f in job["files"]], ["pending", "pending"])
        self.assertEqual([p.name for p in self.output.iterdir()], [".ft"])
        self.assertEqual(self.calls, [])

    def test_project_plan_replay_download_and_handoff_preserve_one_to_many_mapping(self):
        saved = self.root / "selected records.json"
        plan = self.json("plan", PROJECT, "--ena-report", self.rows, "-o", saved)
        self.assertEqual(json.loads(saved.read_bytes()), plan)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual((plan["kind"], plan["status"], plan["record_count"]), ("ena", "ready", 2))
        names = [name for row in plan["records"] for name in row["files"]]
        self.assertEqual(len(names), 3)
        self.assertEqual(self.calls, [])
        self.rows.unlink()
        job = self.json("get", saved, "-o", self.output)
        self.assertEqual((job["state"], job["completed"]), ("complete", 3))
        self.assertCountEqual(self.calls, names)
        for name in names:
            self.assertEqual((self.output / name).read_bytes(), self.bodies[name])

        output = self.root / "handoff.tsv"
        checked = self.json("local", "verify", "@" + job["job_id"][:8], "-o", output)
        self.assertEqual(checked["state"], "complete")
        self.assertEqual(checked["provenance"]["accession"], PROJECT)
        self.assertEqual(checked["provenance"]["retrieved_at"], plan["retrieved_at"])
        self.assertEqual(len(self.calls), 3)
        tsv = output.read_text()
        for private in ("https://", "SYNTHETIC_PRIVATE_TITLE", str(self.root)):
            self.assertNotIn(private, tsv)
        rows = list(csv.DictReader(io.StringIO(tsv), delimiter="\t"))
        self.assertEqual([r["run_accession"] for r in rows], ["ERR000001", "ERR000002", "ERR000002"])
        self.assertEqual([r["sample_accession"] for r in rows], ["ERS000001", "ERS000002", "ERS000002"])
        for row in rows:
            self.assertEqual(row["checksum_origin"], "ena_file_report")
            self.assertEqual(row["md5"], row["source_md5"])
            self.assertEqual(row["source_sha256"], "")
            self.assertEqual(row["sha256"], hashlib.sha256(self.bodies[row["name"]]).hexdigest())

    def test_next_step_reuses_the_saved_plan_even_with_spaces(self):
        saved = self.root / "selected records.json"
        output = self.invoke("plan", PROJECT, "--ena-report", self.rows, "-o", saved)
        line = next(line for line in output.splitlines() if " get " in line)
        argv = shlex.split(line)
        self.assertEqual(argv[argv.index("get") + 1], str(saved))
        self.assertNotIn("https://", output)
        self.assertNotIn("SYNTHETIC_PRIVATE_TITLE", output)

    def test_metadata_only_has_no_data_urls_and_never_creates_a_job(self):
        self.write("records.json", [dict(self.single, fastq_md5=""), self.pair])
        path = self.root / "metadata.tsv"
        preview = self.json("get", PROJECT, "--ena-report", self.rows, "--metadata-only", "-o", path)
        self.assertEqual((preview["status"], preview["record_count"], preview["total"]),
                         ("metadata", 2, 0))
        self.assertNotIn("https://", json.dumps(preview))
        data = list(csv.DictReader(io.StringIO(path.read_text()), delimiter="\t"))
        self.assertEqual(len(data), 2)
        self.assertEqual([row["run_accession"] for row in data], ["ERR000001", "ERR000002"])
        self.assertTrue(all(row["sample_alias"] == "'=1+2" and not row["url"] for row in data))
        self.assertEqual(self.json("local", "list")["jobs"], [])
        self.assertEqual(self.calls, [])

    def test_plan_tsv_has_one_row_per_file_and_explicit_format_takes_priority(self):
        path = self.root / "planned.tsv"
        self.invoke("plan", PROJECT, "--ena-report", self.rows, "-o", path)
        data = list(csv.DictReader(io.StringIO(path.read_text()), delimiter="\t"))
        self.assertEqual(len(data), 3)
        self.assertEqual([row["library_layout"] for row in data], ["SINGLE", "PAIRED", "PAIRED"])
        other = self.root / "explicit.tsv"
        self.invoke("plan", PROJECT, "--ena-report", self.rows, "--format", "json", "-o", other)
        self.assertEqual(json.loads(other.read_bytes())["total"], 3)
        self.assertEqual(self.calls, [])

    def test_restricted_or_incomplete_rows_block_the_whole_job(self):
        cases = [
            (dict(self.pair, status="controlled"), "controlled_access_not_supported"),
            (dict(self.pair, fastq_md5=""), "incomplete_fastq_columns"),
            (dict(self.pair, library_layout=""), "library_layout_unknown"),
            (dict(self.pair, library_layout="SINGLE"), "single_layout_mismatch"),
            (dict(self.pair, fastq_ftp=self.pair["fastq_ftp"].replace("_2.", "_3.")),
             "paired_files_incomplete"),
            (dict(self.pair, fastq_ftp=self.pair["fastq_ftp"].replace("/ERR000002/", "/ERR000009/")),
             "ena_directory_mismatch"),
        ]
        for bad, reason in cases:
            with self.subTest(reason=reason):
                self.write("records.json", [self.single, bad])
                review = self.json("plan", PROJECT, "--ena-report", self.rows, code=2)
                self.assertEqual((review["status"], review["record_count"], review["total"]),
                                 ("review", 2, 1))
                result = self.json("get", PROJECT, "--ena-report", self.rows, "-o", self.output,
                                   "--submit-only", "--yes", code=2)
                self.assertEqual(result["reason"], "plan_requires_review")
                self.assertEqual(result["issues"][0]["reason"], reason)
                self.assertEqual(result["issues"][0]["index"], 1)
                self.assertFalse(self.output.exists())
        self.assertEqual(self.calls, [])

    def test_edited_and_metadata_only_plans_cannot_be_replayed(self):
        plan = self.json("plan", PROJECT, "--ena-report", self.rows)
        plan["manifest"]["files"][0]["size"] += 1
        meta = self.json("plan", PROJECT, "--ena-report", self.rows, "--metadata-only")
        for source in (plan, meta):
            path = self.write("input.json", source)
            result = self.json("get", path, "--submit-only", "-o", self.output, code=2)
            self.assertEqual(result["reason"], "plan_not_executable")
            self.assertFalse(self.output.exists())
        self.assertEqual(self.calls, [])

    def test_fresh_fingerprint_never_masks_invalid_structure_totals_or_mapping(self):
        from copy import deepcopy
        from fast_transfer.local_jobs import digest

        fresh = self.json("plan", PROJECT, "--ena-report", self.rows)
        cases = [
            lambda p: p.update(total_bytes=10),
            lambda p: p.update(total=True),
            lambda p: p.update(origin="https://private.invalid/?key=SECRET"),
            lambda p: p.update(retrieved_at="2026-02-31T17:00:00Z"),
            lambda p: p.update(unrecognized="SECRET"),
            lambda p: p["records"].__setitem__(0, None),
            lambda p: p["records"][0].update(files=[[]]),
            lambda p: p["records"][0].update(files=[p["records"][1]["files"][0]]),
            lambda p: p["records"][0].update(index=False),
            lambda p: p["records"][0].update(access="controlled"),
            lambda p: p["records"][0].update(sample_accession="SAMN9876"),
            lambda p: p["records"][0].update(sample_title="PRIVATE\nNEXT"),
            lambda p: p["records"][0].update(files=[]),
            lambda p: p["manifest"]["files"][0]["source"].update(study_accession="PRJNA1"),
            lambda p: p["manifest"]["files"][0].update(size=None),
            lambda p: p.update(kind="manifest"),
        ]
        for index, mutate in enumerate(cases):
            with self.subTest(index=index):
                plan = deepcopy(fresh)
                plan.pop("plan_sha256")
                mutate(plan)
                plan["plan_sha256"]=digest(plan)
                path = self.write("edited.json",plan)
                for args in [("plan", path, "--format", "tsv", "-o", self.output),
                             ("get", path, "--submit-only", "-o", self.output)]:
                    result = self.json(*args,code=2)
                    self.assertEqual(result["reason"],"plan_not_executable")
                    self.assertNotIn("SECRET",json.dumps(result))
                    self.assertFalse(self.output.exists())
        self.assertFalse(self.calls)

    def test_versioned_catalog_source_is_pinned_in_the_job(self):
        source = dict(
            access="public", record_url="https://example.invalid/record", version="edition-A",
            checksum_url="https://example.invalid/checksums",
            redistribution=dict(status="reviewed", basis_url="https://example.invalid/info",
                                note="PRIVATE_NOTE"),
        )
        item = dict(name="table.txt", url=LINK, size=len(TEXT), sha256=SHA, source=source)
        path = self.write("v1.json", dict(schema_version=1, files=[item]))
        saved = self.json("catalog", "add", "notes@v1", path)
        self.json("catalog", "add", "notes@v2", path)
        path.unlink()
        choice = self.json("plan", "notes", code=2)
        self.assertEqual(choice["reason"], "catalog_version_required")
        self.assertCountEqual(choice["choices"], ["notes@v1", "notes@v2"])
        self.assertEqual(self.json("plan", "catalog:notes@v1")["kind"], "catalog")
        job = self.json("get", "notes@v1", "--submit-only", "-o", self.output)
        self.assertEqual(job["state"], "ready")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.json("local", "run", self.output)["state"], "complete")
        result = self.json("local", "report", self.output)
        self.assertEqual(result["manifest_sha256"], saved["manifest_sha256"])
        self.assertEqual(result["provenance"]["accession"], "notes@v1")
        self.assertEqual(result["files"][0]["source_version"], "edition-A")
        self.assertEqual(self.calls, ["table.txt"])

    def test_public_link_missing_evidence_fails_closed_then_submits_with_proof(self):
        review = self.json("plan", LINK, code=2)
        self.assertEqual({issue["reason"] for issue in review["issues"]},
                         {"size_required", "source_checksum_required"})
        hint = self.invoke("plan", LINK, code=2)
        self.assertIn("--size", hint)
        self.assertIn("--sha256", hint)
        self.json("get", LINK, "--submit-only", "-o", self.output, code=2)
        self.assertFalse(self.output.exists())
        error = self.json("plan", LINK + "?key=DO_NOT_ECHO", code=1)
        self.assertEqual(error["reason"], "credential_or_query_url_not_supported")
        job = self.json("get", *self.link, "--submit-only", "--name", "notes.txt", "-o", self.output)
        self.assertEqual(job["state"], "ready")
        self.assertEqual(self.calls, [])
        self.json("local", "run", self.output)
        result = self.json("local", "verify", self.output)
        file = result["files"][0]
        self.assertEqual((file["path"], file["source_version"]), ("notes.txt", "edition-1"))
        self.assertEqual((file["checksum_origin"], file["sha256"]), ("provided", SHA))
        self.assertEqual((self.output / "notes.txt").read_bytes(), TEXT)
        self.assertEqual(self.calls, ["table.txt"])

    def test_thresholds_require_confirmation_and_do_not_waive_file_budget(self):
        for policy, expected in [
            (dict(confirm_above_bytes=len(TEXT) - 1), ["byte_threshold"]),
            (dict(confirm_above_percent=0), ["free_space_threshold"]),
            (dict(confirm_above_bytes=0, confirm_above_percent=0),
             ["byte_threshold", "free_space_threshold"]),
        ]:
            config = self.write("policy.json", policy)
            response = self.json("get", *self.link, "--config", config, "-o", self.output, code=2)
            self.assertEqual(response["reason"], "download_confirmation_required")
            self.assertCountEqual(response["reasons"], expected)
            self.assertEqual(response["planned_bytes"], len(TEXT))
            self.assertFalse(self.output.exists())
        blocked = self.json("get", *self.link, "--config", config, "--yes", "--max-file-bytes", 1,
                            "-o", self.output, code=2)
        self.assertEqual(blocked["reason"], "file_budget_exceeded")
        self.assertFalse(self.output.exists())
        self.assertFalse(self.calls)
        job = self.json("get", *self.link, "--config", config, "--yes", "-o", self.output)
        self.assertEqual(job["state"], "complete")
        self.assertEqual(self.calls, ["table.txt"])

    def test_invalid_policy_and_output_collisions_leave_existing_files_intact(self):
        for policy in ({"confirm_above_percent": 101}, {"timeout": False}, {"unknown": 1}):
            config = self.write("policy.json", policy)
            error = self.json("get", *self.link, "--config", config, "-o", self.output, code=1)
            self.assertEqual(error["reason"], "invalid_transfer_policy")
        original = self.root / "keep.json"
        original.write_text("keep")
        alias = self.root / "alias.json"
        alias.symlink_to(original)
        for target in (original, alias):
            self.json("plan", *self.link, "-o", target, code=1)
            self.json("get", PROJECT, "--ena-report", self.rows, "--metadata-only",
                      "-o", target, code=1)
        self.output.mkdir()
        self.json("get", *self.link, "-o", self.output, code=1)
        self.assertEqual(original.read_text(), "keep")
        self.assertTrue(alias.is_symlink())
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertEqual(self.calls, [])

    def test_mocked_failed_item_is_identifiable_and_retry_only_fetches_it(self):
        name = "ERR000002_1.fastq.gz"
        original = self.bodies[name]
        self.bodies[name] = b"!" * len(original)
        job = self.json("get", PROJECT, "--ena-report", self.rows, "-o", self.output, code=2)
        self.assertEqual((job["state"], job["completed"], job["failed"]), ("partial", 2, 1))
        issues = self.json("local", "report", self.output, "--failed-only")
        self.assertEqual(issues["files"][0]["reason"], "source_checksum_mismatch")
        self.assertEqual(issues["files"][0]["run_accession"], "ERR000002")
        self.assertFalse((self.output / name).exists())
        self.calls.clear()
        self.bodies[name] = original
        recovered = self.json("local", "retry", "@" + job["job_id"][:12])
        self.assertEqual((recovered["state"], recovered["completed"]), ("complete", 3))
        self.assertEqual(self.calls, [name])
