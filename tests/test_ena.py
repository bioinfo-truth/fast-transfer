"""ENA report boundaries. No remote services or biological payloads are used."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fast_transfer import download, ena, intake, local_jobs
from test_safe_download import Response


def record():
    return dict(
        study_accession="PRJEB1000",
        secondary_study_accession="ERP1000",
        experiment_accession="ERX1000",
        sample_accession="SAMEA1000",
        secondary_sample_accession="ERS1000",
        sample_alias="=input()",
        run_accession="ERR1001",
        first_public="2021-03-01",
        last_updated="2022-01-01",
        library_layout="PAIRED",
        instrument_platform="EXAMPLE",
        fastq_ftp=";".join(
            f"ftp.sra.ebi.ac.uk/vol1/fastq/ERR100/ERR1001/ERR1001_{i}.fastq.gz" for i in (1, 2)
        ),
        fastq_bytes="12;13",
        fastq_md5=";".join(["a" * 32, "b" * 32]),
    )


class Adapter(unittest.TestCase):
    def test_fixed_public_endpoint_query_and_resource_closure(self):
        row = record()
        response = Response(json.dumps([row]).encode())
        with (
            patch.object(ena, "public_addresses", return_value=["8.8.8.8"]) as resolve,
            patch.object(ena, "PinnedHTTPSConnection") as connect,
        ):
            conn = connect.return_value
            conn.getresponse.return_value = response
            self.assertEqual(ena.file_report("err1001"), [row])
            resolve.assert_called_once_with("www.ebi.ac.uk")
            self.assertEqual(connect.call_args.args[:2], ("www.ebi.ac.uk", "8.8.8.8"))
            method, path = conn.request.call_args.args
            self.assertEqual(method, "GET")
            self.assertEqual(urlsplit(path).path, "/ena/portal/api/filereport")
            params = parse_qs(urlsplit(path).query)
            self.assertEqual(params["accession"], ["ERR1001"])
            self.assertEqual(params["limit"], ["0"])
            self.assertEqual(params["result"], ["read_run"])
            self.assertTrue(response.closed)
            conn.close.assert_called_once()

    def test_bad_id_never_leaves_host(self):
        with patch.object(ena, "public_addresses") as resolve:
            for bad in ("SRR123&x=1", None, "ERR-1", "PRJNA", "SQL1", "DRR١"):
                with self.assertRaisesRegex(intake.InputProblem, "invalid_accession"):
                    ena.file_report(bad)
            resolve.assert_not_called()

    def test_bad_reports_do_not_imply_absence(self):
        for response, reason in [
            (Response(b"", 429), "ena_rate_limited"),
            (Response(b"", 404), "ena_unavailable"),
            (Response(b"", 403), "ena_access_denied"),
            (Response(b"", 302), "ena_unavailable"),
            (Response(b"{}", headers={"Content-Length": "500000000"}), "ena_report_too_large"),
            (Response(b"{}", headers={"Content-Length": "10"}), "ena_response_incomplete"),
            (Response(b"{}", headers={"Content-Encoding": "gzip"}), "invalid_ena_response"),
            (Response(b"[{}"), "invalid_ena_response"),
            (Response(b'[{"x":1,"x":2}]'), "duplicate_json_key"),
            (Response(b"[]" + b" " * 100), "ena_report_too_large"),
        ]:
            with (
                self.subTest(reason=reason),
                patch.object(ena, "LIMIT", 50),
                patch.object(ena, "public_addresses", return_value=["8.8.8.8"]),
                patch.object(ena, "PinnedHTTPSConnection") as connect,
            ):
                connect.return_value.getresponse.return_value = response
                with self.assertRaisesRegex(intake.InputProblem, reason):
                    ena.file_report("ERR1001")
                self.assertTrue(response.closed)
                connect.return_value.close.assert_called_once()
        with patch.object(ena, "public_addresses", side_effect=TimeoutError("PRIVATE")):
            with self.assertRaisesRegex(intake.InputProblem, "ena_timeout"):
                ena.resolve("ERR1001")

    def test_all_supported_record_ids_and_file_order(self):
        row = record()
        for field in ena.ID_FIELDS:
            result = ena.parse([row], row[field])
            self.assertFalse(result["issues"])
            files = result["manifest"]["files"]
            self.assertEqual(
                [e["name"] for e in files], ["ERR1001_1.fastq.gz", "ERR1001_2.fastq.gz"]
            )
            self.assertTrue(all(x["url"].startswith("https://ftp.sra.ebi.ac.uk/") for x in files))
            self.assertEqual(files[1]["source"]["sample_accession"], "SAMEA1000")
            self.assertEqual(files[1]["size"], 13)
            self.assertEqual(files[1]["md5"], "b" * 32)
            self.assertEqual(intake.assess(result["manifest"])["status"], "rejected")
            self.assertEqual(local_jobs.assess_local(result["manifest"])["status"], "accepted")
        self.assertEqual(ena.parse([], "SRR1")["issues"][0]["reason"], "no_public_records")
        for acc in ("SRR123", "DRR123", "PRJNA123", "PRJDB123", "SRP100", "ERP200", "DRP300"):
            self.assertEqual(ena.identifier(acc), acc)

    def test_bad_rows_never_make_an_executable_pair(self):
        raw = record()
        paths = raw["fastq_ftp"]
        for update, reason in [
            (dict(access="controlled"), "controlled_access_not_supported"),
            (dict(status="controlled"), "controlled_access_not_supported"),
            (dict(controlled_access=True), "controlled_access_not_supported"),
            (dict(access="unknown"), "public_access_unconfirmed"),
            (dict(first_public=""), "public_access_unconfirmed"),
            (dict(first_public="9999-12-31"), "public_access_unconfirmed"),
            (dict(sample_accession=""), "incomplete_sample_mapping"),
            (dict(study_accession="PRJEB777"), "ena_accession_mismatch"),
            (dict(run_accession=""), "invalid_run_accession"),
            (dict(fastq_bytes="12"), "incomplete_fastq_columns"),
            (dict(fastq_bytes="0;2"), "invalid_ena_size"),
            (dict(fastq_md5="a" * 32 + ";bad"), "invalid_ena_md5"),
            (
                dict(fastq_ftp=paths.replace("ftp.sra.ebi.ac.uk", "example.org")),
                "invalid_ena_file_url",
            ),
            (dict(fastq_ftp=paths.replace("_2.", "_1.")), "duplicate_filename"),
            (dict(fastq_ftp=paths.replace("ERR1001_", "ERR1000_")), "ena_filename_mismatch"),
            (dict(fastq_ftp=paths.replace("fastq/", "../")), "invalid_ena_file_url"),
            (dict(fastq_ftp=paths.replace("ERR1001/", "ERR1000/")), "ena_directory_mismatch"),
            (dict(fastq_ftp=paths.replace("_2.", "_3.")), "paired_files_incomplete"),
            (dict(library_layout="SINGLE"), "single_layout_mismatch"),
            (dict(library_layout="UNKNOWN"), "library_layout_unknown"),
            (dict(last_updated="invalid"), "invalid_source_date"),
            (dict(sample_title="unsafe\ninput"), "invalid_ena_field"),
        ]:
            with self.subTest(reason=reason):
                result = ena.parse([dict(raw, **update)], "PRJEB1000")
                self.assertEqual(result["issues"][0]["reason"], reason)
                self.assertEqual(result["manifest"]["files"], [])
        self.assertEqual(ena.parse([raw, raw], "ERR1001")["issues"][0]["reason"], "duplicate_run")

    def test_unknown_vs_only_archive_and_incomplete_fastq(self):
        row = dict(record(), fastq_ftp="", fastq_md5="", fastq_bytes="")
        result = ena.parse([row], "ERP1000")
        self.assertEqual(result["issues"][0]["reason"], "fastq_availability_unknown")
        row.update(
            sra_ftp="ftp.sra.ebi.ac.uk/vol1/sra/ERR1001.sra", sra_md5="a" * 32, sra_bytes="12"
        )
        result = ena.parse([row], "ERR1001")
        self.assertEqual(result["issues"][0]["reason"], "sra_conversion_required")
        self.assertEqual(result["manifest"]["files"], [])
        self.assertEqual(
            result["records"][0]["archive_candidates"][0]["source"]["file_type"], "sra"
        )
        row["fastq_md5"] = "a" * 32
        result = ena.parse([row], "ERR1001")
        self.assertEqual(result["issues"][0]["reason"], "incomplete_fastq_columns")
        self.assertNotIn("archive_candidates", result["records"][0])

    def test_local_metadata_cannot_become_a_private_order(self):
        entry = ena.parse([record()], "ERR1001")["manifest"]["files"][0]
        with self.assertRaisesRegex(intake.InputProblem, "intake_rejected"):
            download.download_verified(entry, Path("unused"), 100)
        for bad in (
            dict(entry, url="https://example.org/a"),
            dict(entry, source={**entry["source"], "access": "controlled"}),
            dict(entry, source={**entry["source"], "file_type": "other"}),
        ):
            with self.assertRaisesRegex(intake.InputProblem, "intake_rejected"):
                download.download_verified(bad, Path("unused"), 100, local_only=True)
