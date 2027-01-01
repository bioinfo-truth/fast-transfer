"""Local practice, short commands and display labels from a clean home."""

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fast_transfer import cli, local_board, local_jobs


class FirstRun(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.output = self.root / "my batch"
        self.index = self.root / "state"
        for guard in (
            patch.dict(os.environ, HOME=str(self.root), XDG_STATE_HOME=str(self.index)),
            patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS")),
            patch("socket.create_connection", side_effect=AssertionError("unexpected network")),
            patch(
                "fast_transfer.local_jobs.download_verified", side_effect=AssertionError("network")
            ),
            patch("fast_transfer.client.request", side_effect=AssertionError("private order")),
        ):
            guard.start()
            self.addCleanup(guard.stop)

    def invoke(self, *argv, code=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = cli.main([str(arg) for arg in argv])
        self.assertEqual(status, code, (out.getvalue()[:500], err.getvalue()[:500]))
        self.assertFalse(err.getvalue())
        return out.getvalue()

    def json(self, *argv, code=0):
        return json.loads(self.invoke(*argv, "--json", code=code))

    def test_discovery_and_ephemeral_offline_job(self):
        help_page = self.invoke()
        for term in ("demo --local", "plan INPUT", "status @ID", "board", "web"):
            self.assertIn(term, help_page)
        self.assertEqual(self.json()["shortcuts"]["jobs"], "list")
        row = self.json("demo", "--local")
        self.assertEqual(
            (row["completed"], row["verified_bytes"], row["downloaded_bytes"]), (2, 11, 0)
        )
        self.assertEqual(row["provenance"], {"kind": "demo"})
        self.assertFalse(row["registered"] or row["kept"] or self.index.exists())
        self.assertIn("Temporary files removed", self.invoke("demo", "--local"))
        self.assertEqual(self.json("jobs")["jobs"], [])
        self.json("demo", "-o", self.output, code=1)
        self.assertFalse(self.output.exists())

    def test_kept_job_verifies_and_can_be_labeled_without_changing_id(self):
        row = self.json("demo", "--local", "-o", self.output)
        self.assertTrue(row["registered"] and row["kept"])
        self.assertEqual(os.stat(self.output).st_mode & 0o777, 0o700)
        handle = "@" + row["job_id"][:12]
        status = self.json("status", handle, "--watch")
        self.assertEqual((status["state"], status["label"]), ("complete", "Offline demo"))
        before = (self.output / ".ft/spec.json").read_bytes()
        new = "本地练习 042"
        self.assertEqual(self.json("label", handle, new)["job_id"], row["job_id"])
        self.assertEqual((self.output / ".ft/spec.json").read_bytes(), before)
        self.assertEqual(self.json("jobs")["jobs"][0]["label"], new)
        self.assertIn("Label  " + new, self.invoke("board", "--once"))
        self.assertIn(new, self.invoke("jobs"))
        self.assertNotIn("+1 files", self.invoke("jobs"))
        self.assertEqual(self.json("verify", handle)["state"], "complete")
        self.assertEqual(self.json("report", self.output)["completed"], 2)
        self.assertIn("Delivery records", self.invoke("deliveries", handle))
        self.assertEqual(self.json("register", self.output)["job_id"], row["job_id"])
        self.assertEqual(
            self.json("demo", "--local", "-o", self.output, code=1)["reason"], "output_exists"
        )
        self.assertEqual((self.output / ".ft/spec.json").read_bytes(), before)

    def test_missing_demo_file_never_starts_a_download_when_retried(self):
        self.json("demo", "--local", "-o", self.output)
        file = self.output / "hello.txt"
        file.unlink()
        result = self.json("retry", self.output, code=2)
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["files"][0]["reason"], "local_file_missing")
        self.assertFalse(file.exists())
        self.assertEqual(local_jobs.Job(self.output).control("status")["completed"], 1)

    def test_unavailable_job_is_held_until_explicit_label_repair(self):
        row = self.json("demo", "--local", "-o", self.output)
        handle = "@" + row["job_id"][:12]
        label = self.output / ".ft/label.json"
        state = self.output / ".ft/state.json"
        before = state.read_bytes()
        for damaged in ("{}", "not JSON", '{"job_id":"another","label":"name"}'):
            label.write_text(damaged)
            label.chmod(0o600)
            self.assertEqual(self.json("jobs")["jobs"][0]["state"], "unavailable")
            for action in ("retry", "pause", "cancel", "verify", "report"):
                result = self.json(action, handle, code=2)
                self.assertEqual(result["reason"], "invalid_job_label")
            self.assertEqual(state.read_bytes(), before)
            self.assertEqual(self.json("label", handle, "Repaired")["state"], "complete")
            self.assertEqual(self.json("jobs")["jobs"][0]["label"], "Repaired")

    def test_mcp_parse_errors_cannot_be_confused_with_protocol_responses(self):
        for flags in (["--json", "mcp", "--bad"], ["--no-color", "mcp", "--json", "--bad"]):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(cli.main(flags), 2)
            self.assertFalse(out.getvalue())
            self.assertEqual(json.loads(err.getvalue())["reason"], "invalid_arguments")

    def test_labels_reject_controls_unsafe_text_and_oversized_input(self):
        self.json("demo", "--local", "-o", self.output)
        for name in [
            "",
            " ",
            "a" * 49,
            "x\x1b[m",
            "https://test.invalid",
            "a\nb",
            "x\N{RIGHT-TO-LEFT OVERRIDE}b",
        ]:
            row = self.json("label", self.output, name, code=2)
            self.assertEqual(row["reason"], "invalid_job_label")
        self.assertEqual(self.json("jobs")["jobs"][0]["label"], "Offline demo")
        for width in range(1, 66):
            clipped = local_board.shorten("中文文件名" * 8 + ".txt", width)
            self.assertLessEqual(sum(map(local_board._width, clipped)), width)

    def test_shortcuts_have_identical_parsing_and_keep_private_orders_separate(self):
        for verb, action in cli.SHORTCUTS.items():
            self.assertEqual(
                cli.expand_shortcuts(["--json", "--no-color", verb, "arg"]),
                ["--json", "--no-color", "local", action, "arg"],
            )
        self.assertEqual(cli.parser().parse_args(["status", "PRIVATE"]).command, "status")
        self.assertEqual(
            cli.parser().parse_args(["status", "--watch", "@abcd1234"]).command, "local"
        )
        self.assertEqual(
            cli.parser().parse_args(["status", "--interval", "3", "@abcd1234"]).command, "local"
        )
        self.assertEqual(cli.parser().parse_args(["catalog", "list"]).command, "catalog")
        self.assertEqual(cli.parser().parse_args(["get", "jobs", "-o", "run"]).input, "jobs")
        self.assertEqual(cli.parser().parse_args(["--json", "run", "DIR", "-b"]).background, True)
        self.assertEqual(self.json("status", "@notvalid", code=2)["reason"], "invalid_job_id")
