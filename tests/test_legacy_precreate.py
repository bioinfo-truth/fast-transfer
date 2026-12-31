"""Offline tests for the legacy handoff, independent of the private order service."""

import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
import runpy
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from fast_transfer.intake import InputProblem
from fast_transfer.r2_precreate_cleanup import reconcile_precreate
from fast_transfer.task import Task, encoded, fail

ROOT = Path(__file__).resolve().parents[1]


class LegacyPrecreate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tasks = Path(tmp.name)
        manifest = json.loads((ROOT / "examples/ncbi-ecoli/manifest.json").read_bytes())
        entry = manifest["files"][0]
        entry.update(name="fixture.fna", size=4, md5=hashlib.md5(b"test").hexdigest())
        entry.pop("sha256", None)
        task = Task.create(self.tasks, manifest)
        with task.locked() as td:
            files, settings, _ = task.context(td)
            digest = task.spec_digest(files, settings)
        self.claim = dict(request_id="A", index=0, job_id=task.job_id, token="active")
        self.key = f"orders/{task.job_id}/0/fixture.fna"
        self.expected = dict(key=self.key, bytes=4, etag='"abc-1"')
        self.intent = dict(remote="fixture", blocks=[entry["md5"]], bytes=4)
        self.db = db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE r2_service(id PRIMARY KEY,active);
            CREATE TABLE r2_files(request_id,idx,phase,reserved,data);
            CREATE TABLE r2_order_state(request_id PRIMARY KEY,job_id,state,reason);
            CREATE TABLE task_bindings(request_id,job_id,spec_sha256);
            CREATE TABLE r2_operations(request_id,idx,kind,part,intent,outcome,receipt,
                PRIMARY KEY(request_id,idx,kind,part));
            INSERT INTO r2_files VALUES('A',0,'staged',4,NULL),('B',0,'staged',7,NULL);
        """)
        db.execute("INSERT INTO r2_service VALUES(1,?)", (encoded(self.claim),))
        db.execute("INSERT INTO r2_order_state VALUES('A',?,'ready',NULL)", (task.job_id,))
        db.execute("INSERT INTO task_bindings VALUES('A',?,?)", (task.job_id, digest))
        db.execute("INSERT INTO r2_operations VALUES('A',0,'r2_complete',-1,'{}','confirmed',NULL)")
        self.begin(self.claim, "baidu_precreate", self.intent)
        self.set_object(self.expected["etag"])
        self.queue = SimpleNamespace(_locked=lambda: nullcontext(db))
        self._prefetch_claim = Mock(return_value=None)
        self.backend = SimpleNamespace(
            confirm_stopped=Mock(return_value=True),
            existing_r2_object=Mock(return_value=self.expected),
            delete_rejected_r2=Mock(),
            confirm_r2_missing=Mock(return_value=dict(key=self.key, http_status=404)),
        )

    def set_object(self, etag):
        data = dict(
            key=self.key, source=dict(blocks=self.intent["blocks"]), remote="fixture", r2_etag=etag
        )
        self.db.execute("UPDATE r2_files SET data=? WHERE request_id='A'", (encoded(data),))
        self.db.execute(
            "UPDATE r2_operations SET receipt=? WHERE kind='r2_complete'",
            (encoded({**self.expected, "etag": etag}),),
        )
        self.db.commit()

    def _claim(self, db, claim):
        if db.execute("SELECT active FROM r2_service").fetchone()[0] != encoded(claim):
            fail("r2_claim_changed")
        return db.execute(
            "SELECT phase,reserved,data FROM r2_files WHERE request_id='A'"
        ).fetchone()

    def begin(self, claim, kind, intent):
        with self.db:
            self.db.execute(
                "INSERT INTO r2_operations VALUES(?,?,?,-1,?,'unknown',NULL)",
                (claim["request_id"], claim["index"], kind, encoded(intent)),
            )

    def reconcile(self, rejected=False):
        return reconcile_precreate(self, self.backend, self.claim, rejected=rejected)

    def reserved(self):
        return self.db.execute("SELECT reserved FROM r2_files WHERE request_id='A'").fetchone()[0]

    def test_only_matching_rejection_releases_reservation(self):
        result = self.reconcile(True)
        self.assertFalse(result["delivered"])
        self.assertEqual(result["r2_cleanup"], "confirmed_missing")
        self.backend.delete_rejected_r2.assert_called_once()
        self.assertEqual(
            self.db.execute("SELECT phase,reserved FROM r2_files ORDER BY request_id").fetchall(),
            [("held", 0), ("staged", 7)],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT outcome FROM r2_operations WHERE kind='baidu_precreate'"
            ).fetchone(),
            ("unknown",),
        )
        self.assertEqual(self.db.execute("SELECT active FROM r2_service").fetchone(), (None,))

    def test_lost_response_or_old_intent_never_deletes(self):
        self.assertIsNone(self.reconcile())
        self.begin(self.claim, "r2_precreate_cleanup", self.expected)
        self.assertIsNone(self.reconcile())
        self.assertEqual(self.reserved(), 4)
        self.backend.existing_r2_object.return_value = None
        self.assertEqual(self.reconcile()["reason"], "r2_precreate_unknown_source_missing")
        self.backend.delete_rejected_r2.assert_not_called()
        self.assertEqual(self.reserved(), 0)

    def test_recheck_claim_after_head(self):
        def change_owner(*args):
            self.db.execute("UPDATE r2_service SET active=NULL")
            return self.expected

        self.backend.existing_r2_object.side_effect = change_owner
        with self.assertRaisesRegex(InputProblem, "claim_changed"):
            self.reconcile(True)
        self.backend.delete_rejected_r2.assert_not_called()
        self.assertEqual(self.reserved(), 4)

    def test_no_release_on_lost_delete_or_malformed_missing_proof(self):
        self.backend.delete_rejected_r2.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.reconcile(True)
        self.backend.existing_r2_object.return_value = None
        for bad in (
            dict(key=self.key, http_status=404.0),
            dict(key="other", http_status=404),
            dict(key=self.key, http_status=404, untrusted=True),
        ):
            self.backend.confirm_r2_missing.return_value = bad
            with self.assertRaisesRegex(InputProblem, "cleanup_unconfirmed"):
                self.reconcile()
            self.assertEqual(self.reserved(), 4)
        self.backend.confirm_r2_missing.return_value = dict(key=self.key, http_status=404)
        self.reconcile()
        self.assertEqual(self.reserved(), 0)
        self.backend.delete_rejected_r2.assert_called_once()

    def test_reject_ambiguous_etags_and_non_boolean_decision(self):
        with self.assertRaises(InputProblem):
            self.reconcile(1)
        for etag in ("*", '"*"', "  ", "a,b", '"a", "b"', '"broken', True):
            self.set_object(etag)
            with self.assertRaisesRegex(InputProblem, "cleanup_scope"):
                self.reconcile(True)
        self.backend.existing_r2_object.assert_not_called()

    def test_restart_requires_same_authority_and_worker_fence(self):
        self.backend.confirm_stopped.return_value = 1
        with self.assertRaisesRegex(InputProblem, "stop_unconfirmed"):
            self.reconcile(True)
        self.backend.confirm_stopped.return_value = True
        self.backend.version_sha256 = "different"
        with self.assertRaisesRegex(InputProblem, "cleanup_scope"):
            self.reconcile()
        self.backend.delete_rejected_r2.assert_not_called()
        del self.backend.version_sha256
        self.reconcile()
        self.backend.delete_rejected_r2.assert_called_once()

    def test_changed_object_and_conflicting_operations_are_protected(self):
        self.backend.existing_r2_object.return_value = {**self.expected, "etag": "replacement"}
        with self.assertRaisesRegex(InputProblem, "object_changed"):
            self.reconcile(True)
        self.begin(self.claim, "baidu_part", {})
        with self.assertRaisesRegex(InputProblem, "cleanup_scope"):
            self.reconcile()
        self.backend.delete_rejected_r2.assert_not_called()

    def test_prefetch_and_paused_order_cannot_authorize_delete(self):
        self._prefetch_claim.return_value = {}
        with self.assertRaises(InputProblem):
            self.reconcile(True)
        self._prefetch_claim.return_value = None
        self.db.execute("UPDATE r2_order_state SET state='paused'")
        with self.assertRaises(InputProblem):
            self.reconcile(True)
        self.backend.delete_rejected_r2.assert_not_called()
        self.assertEqual(self.reserved(), 4)


class LegacyStaging(unittest.TestCase):
    def test_pinned_outputs_and_refusal_of_unknown_or_linked_inputs(self):
        script = runpy.run_path(str(ROOT / "patches/legacy-precreate/stage.py"))
        for name, source in script["REPLACEMENTS"].items():
            self.assertEqual(
                hashlib.sha256(source.read_bytes()).hexdigest(), script["REVISIONS"]["new"][name]
            )
        with tempfile.TemporaryDirectory() as tmp:
            src, dest = Path(tmp) / "src", Path(tmp) / "out"
            files = {name: b"pass\n" for name in script["REVISIONS"]["base"]}
            src.mkdir()
            script["write_files"](src, files)
            with self.assertRaisesRegex(ValueError, "unknown"):
                script["stage"](src, dest)
            self.assertEqual(script["read_files"](src), files)
            (src / "tests").symlink_to(src / "experiments")
            with self.assertRaisesRegex(ValueError, "symlink"):
                script["stage"](src, dest)
            self.assertFalse(dest.exists())
