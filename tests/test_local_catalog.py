"""The offline catalog uses only locally generated text and placeholder metadata."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from fast_transfer import cli, local_catalog as catalog, local_jobs
from fast_transfer.intake import InputProblem


def manifest(count=1):
    source = dict(
        access="public",
        record_url="https://example.invalid/record",
        version="edition-A",
        checksum_url="https://example.invalid/checksums",
        redistribution=dict(
            status="reviewed", basis_url="https://example.invalid/terms", note="PRIVATE NOTE"
        ),
    )
    files = []
    for i in range(count):
        text = f"File {i}\n".encode()
        files.append(dict(
            name=f"table-{i}.txt",
            url=f"https://example.invalid/file-{i}",
            size=len(text),
            sha256=hashlib.sha256(text).hexdigest(),
            source=source,
        ))
    return dict(schema_version=1, files=files)


class Catalog(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.store = self.state / "fast-transfer/local-catalog"
        self.path = self.root / "original.json"
        self.write(manifest())
        for guard in (
            patch.dict(os.environ, HOME=str(self.root), XDG_STATE_HOME=str(self.state)),
            patch("socket.getaddrinfo", side_effect=AssertionError("offline")),
            patch("fast_transfer.local_jobs.download_verified", side_effect=AssertionError("offline")),
        ):
            guard.start()
            self.addCleanup(guard.stop)

    def write(self, value):
        self.path.write_text(json.dumps(value))

    def invoke(self, *options):
        common = argparse.ArgumentParser(add_help=False)
        common.add_argument("--json", action="store_true")
        parser = argparse.ArgumentParser()
        catalog.add_parser(parser.add_subparsers(dest="command"), common)
        args = parser.parse_args(["catalog", *map(str, options)])
        out = io.StringIO()
        with redirect_stdout(out):
            result = catalog.command(args, cli.Display(args), cli.size)
        self.assertEqual(result, 0)
        for private in ("https://", "example.invalid", "PRIVATE NOTE", str(self.root)):
            self.assertNotIn(private, out.getvalue())
        return out.getvalue()

    def test_empty_listing_and_lookup_are_read_only(self):
        self.assertEqual(json.loads(self.invoke("list", "--json"))["items"], [])
        self.assertIn("catalog add", self.invoke("list"))
        with self.assertRaisesRegex(InputProblem, "catalog_not_found"):
            catalog.lookup("tables@release-1")
        self.assertFalse(self.state.exists())

    def test_add_show_lookup_keep_a_private_copy_and_original_versions(self):
        expected = manifest(2)
        expected["files"][0]["source"] = dict(expected["files"][0]["source"], version="初版")
        self.write(expected)
        result = json.loads(self.invoke("add", "Tables@2026.12", self.path, "--json"))
        self.assertEqual(result["reference"], "tables@2026.12")
        self.assertEqual(result["manifest_sha256"], local_jobs.digest(expected))
        self.assertEqual(result["total"], 2)
        self.path.unlink()
        self.assertEqual(catalog.lookup("TABLES@2026.12"), expected)
        view = json.loads(self.invoke("show", "tables@2026.12", "--json"))
        self.assertEqual([r["source_version"] for r in view["files"]], ["初版", "edition-A"])
        self.assertEqual(view["files"][0]["source_checksums"]["sha256"], expected["files"][0]["sha256"])
        self.assertIn("table-0.txt", self.invoke("show", "tables@2026.12"))
        self.assertEqual(self.store.stat().st_mode & 0o777, 0o700)
        item = self.store / "tables@2026.12.json"
        self.assertEqual(item.stat().st_mode & 0o777, 0o600)
        self.assertEqual(item.stat().st_nlink, 1)
        self.assertFalse((self.store.parent / "local-jobs").exists())

    def test_list_and_show_never_guess_the_latest_release(self):
        for ref in ("tables@v2", "tables@v1", "notes@v1+build"):
            catalog.add(ref, self.path)
        versions = json.loads(self.invoke("show", "tables", "--json"))
        self.assertEqual(versions["status"], "select_version")
        self.assertEqual([r["reference"] for r in versions["items"]], ["tables@v1", "tables@v2"])
        self.assertEqual(json.loads(self.invoke("list", "TABLES", "--json"))["items"], versions["items"])
        self.assertEqual(len(catalog.listing()["items"]), 3)
        with self.assertRaisesRegex(InputProblem, "catalog_version_required"):
            catalog.lookup("tables")
        with self.assertRaisesRegex(InputProblem, "catalog_not_found"):
            catalog.lookup("tables@V1")
        with self.assertRaisesRegex(InputProblem, "catalog_not_found"):
            catalog.show("unknown")

    def test_names_and_versions_are_bounded_filename_components(self):
        for ref in ("", "@v1", ".@v", "tab", "tab@", "../X@v1", "a@../x", "x@@1", "a@.hidden",
                    "x y@a", "a@v\n", "a@/abs", "a@=1", "x" * 65 + "@1", "x@" + "v" * 65):
            with self.subTest(ref=ref), self.assertRaises(InputProblem):
                catalog.add(ref, self.path)
        self.assertFalse(self.state.exists())

    def test_invalid_and_unreviewed_input_never_creates_a_record(self):
        for field, invalid, status in (
            ("sha256", None, "manual_review"),
            ("source", None, "manual_review"),
            ("url", "https://example.invalid/data?private=true", "rejected"),
            ("extra", "untrusted", "rejected"),
        ):
            doc = manifest()
            if invalid is None:
                doc["files"][0].pop(field)
            else:
                doc["files"][0][field] = invalid
            self.write(doc)
            with self.assertRaises(InputProblem) as caught:
                catalog.add("tables@v1", self.path)
            self.assertEqual(caught.exception.status, status)
            self.assertNotIn("private=true", json.dumps(caught.exception.intake_report))
        self.path.write_text('{"schema_version":1,"files":[],"files":[]}')
        with self.assertRaisesRegex(InputProblem, "duplicate_json_key"):
            catalog.add("tables@v1", self.path)
        self.assertFalse(self.state.exists())

    def test_accepted_local_only_links_cannot_become_reviewed_catalog_pins(self):
        value = manifest()
        value.update(schema_version=2, scope="local")
        entry = value["files"][0]
        entry["source"] = dict(kind="https", checksum_origin="provided", access="public",
                               record_url=entry["url"], version="edition-1")
        self.assertEqual(local_jobs.assess_local(value)["status"], "accepted")
        self.write(value)
        with self.assertRaisesRegex(InputProblem, "invalid_catalog_manifest"):
            catalog.add("tables@v1", self.path)
        self.assertFalse(self.state.exists())

    def test_malformed_file_paths_and_oversized_inputs_are_rejected(self):
        alias = self.root / "alias"
        alias.symlink_to(self.path)
        pipe = self.root / "pipe"
        os.mkfifo(pipe)
        for invalid in (alias, self.root, pipe, self.root / "missing"):
            with self.assertRaisesRegex(InputProblem, "invalid_catalog_manifest"):
                catalog.add("tables@v1", invalid)
        with self.path.open("wb") as stream:
            stream.truncate(local_jobs.LOCAL_BYTES + 1)
        with self.assertRaisesRegex(InputProblem, "manifest_too_large"):
            catalog.add("tables@v1", self.path)
        self.assertFalse(self.state.exists())

    def test_duplicate_and_conflicting_releases_cannot_replace_a_pin(self):
        catalog.add("tables@v1", self.path)
        path = self.store / "tables@v1.json"
        original = path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes()
        with self.assertRaisesRegex(InputProblem, "catalog_version_exists"):
            catalog.add("TABLES@v1", self.path)
        self.write(manifest(2))
        with self.assertRaisesRegex(InputProblem, "catalog_version_conflict"):
            catalog.add("tables@v1", self.path)
        self.assertEqual((path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes()), original)
        self.assertEqual(list(self.store.iterdir()), [path])

    def test_simultaneous_additions_leave_one_complete_record(self):
        other = self.root / "second.json"
        other.write_text(json.dumps(manifest(2)))
        gate = threading.Barrier(2)

        def submit(path):
            gate.wait(timeout=3)
            try:
                return catalog.add("tables@v1", path)["status"]
            except InputProblem as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, (self.path, other)))
        self.assertCountEqual(results, ["added", "catalog_version_conflict"])
        self.assertIn(catalog.lookup("tables@v1"), (manifest(), manifest(2)))
        self.assertEqual(len(list(self.store.iterdir())), 1)

    def test_corruption_and_label_substitution_do_not_hide_other_pins(self):
        catalog.add("tables@v1", self.path)
        catalog.add("tables@v2", self.path)
        path = self.store / "tables@v1.json"
        copied = self.store / "tables@v3.json"
        copied.write_bytes(path.read_bytes())
        copied.chmod(0o600)
        record = json.loads(path.read_bytes())
        record["manifest"]["files"][0]["size"] += 1
        path.write_text(json.dumps(record, sort_keys=True, separators=(",", ":")))
        for ref in ("tables@v1", "tables@v3"):
            with self.assertRaisesRegex(InputProblem, "catalog_entry_invalid"):
                catalog.lookup(ref)
        items = catalog.listing()["items"]
        self.assertEqual([item["status"] for item in items], ["unavailable", "available", "unavailable"])
        self.assertEqual(catalog.lookup("tables@v2"), manifest())
        with self.assertRaisesRegex(InputProblem, "catalog_entry_invalid"):
            catalog.add("tables@v1", self.path)

    def test_private_files_and_directory_are_enforced(self):
        catalog.add("tables@v1", self.path)
        path = self.store / "tables@v1.json"
        path.chmod(0o644)
        with self.assertRaisesRegex(InputProblem, "catalog_entry_invalid"):
            catalog.lookup("tables@v1")
        path.chmod(0o600)
        target = self.root / "target"
        os.link(path, target)
        with self.assertRaisesRegex(InputProblem, "catalog_entry_invalid"):
            catalog.lookup("tables@v1")
        path.unlink()
        path.symlink_to(target)
        with self.assertRaisesRegex(InputProblem, "catalog_entry_invalid"):
            catalog.add("tables@v1", self.path)
        self.assertTrue(path.is_symlink())
        self.store.chmod(0o750)
        with self.assertRaisesRegex(InputProblem, "unsafe_catalog"):
            catalog.listing()

    def test_unsafe_state_or_redirected_store_does_not_receive_data(self):
        with patch.dict(os.environ, XDG_STATE_HOME="relative"):
            with self.assertRaisesRegex(InputProblem, "invalid_state_home"):
                catalog.add("tables@v1", self.path)
        outside = self.root / "outside"
        outside.mkdir(mode=0o700)
        self.store.parent.mkdir(mode=0o700, parents=True)
        self.store.symlink_to(outside)
        with self.assertRaisesRegex(InputProblem, "unsafe_catalog"):
            catalog.add("tables@v1", self.path)
        self.assertEqual(list(outside.iterdir()), [])

    def test_failed_write_leaves_no_record_or_tempfile(self):
        with patch.object(catalog.os, "link", side_effect=OSError("PRIVATE")):
            with self.assertRaisesRegex(InputProblem, "catalog_write_failed"):
                catalog.add("tables@v1", self.path)
        self.assertEqual(list(self.store.iterdir()), [])
        self.assertEqual(catalog.listing()["items"], [])

    def test_local_manifest_limits_are_independent_of_order_intake(self):
        self.write(manifest(1000))
        self.assertEqual(catalog.add("tables@v1", self.path)["total"], 1000)
        self.assertEqual(len(catalog.lookup("tables@v1")["files"]), 1000)
        self.write(manifest(local_jobs.LOCAL_FILES + 1))
        with self.assertRaisesRegex(InputProblem, "intake_rejected") as caught:
            catalog.add("tables@v2", self.path)
        self.assertIn("too_many_local_files", caught.exception.intake_report["reasons"])
