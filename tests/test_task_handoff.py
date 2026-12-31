"""Synthetic private records exercise export admission; no cloud verification claim."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from fast_transfer.intake import InputProblem
from support.task_verification import seed_verification
from fast_transfer.task import Task, encoded
from fast_transfer.task_handoff import export_handoff


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.root.chmod(0o700)
        manifest=json.loads((Path(__file__).resolve().parents[1]/'examples/ncbi-ecoli/manifest.json').read_text())
        self.task=Task.create(self.root,manifest)
        entry=manifest['files'][0]
        self.receipt={'path':'/apps/Xtransfer/mvp-validation/'+self.task.job_id+'/'+entry['name'],
                      'fs_id':123,'bytes':entry['size'],'md5':entry['md5'],'sha256':'a'*64}
        seed_verification(self.task, self.receipt, 'b'*64)
        self.output=self.root/'handoff.json'

    def test_whitelist_private_export_and_digest(self):
        result=export_handoff(self.task,self.output)
        raw=self.output.read_bytes();doc=json.loads(raw)
        self.assertEqual(result['handoff_sha256'],hashlib.sha256(raw).hexdigest())
        self.assertEqual(self.output.stat().st_mode & 0o777,0o600)
        self.assertFalse(doc['delivered']);self.assertEqual(doc['files'][0]['fs_id'],123)
        self.assertEqual(set(doc['files'][0]),{'index','name','path','fs_id','bytes','md5','sha256'})
        for word in ('uploadid','token','cookie'):self.assertNotIn(word,raw.decode().lower())

    def test_fixture_and_incomplete_refused(self):
        for kind,phase in [('test-fixture','test_cloud_verified'),('official-api','uploading')]:
            with self.task.locked() as db:
                with db:
                    db.execute('UPDATE upload_context SET kind=?',(kind,))
                    db.execute('UPDATE files SET phase=?',(phase,))
            with self.assertRaises(InputProblem):export_handoff(self.task,self.output)
            self.assertFalse(self.output.exists())

    def test_unknown_effect_refused(self):
        with self.task.locked() as db:
            with db:db.execute("UPDATE operations SET outcome='unknown',receipt=NULL WHERE operation='commit'")
        with self.assertRaises(InputProblem):export_handoff(self.task,self.output)
        self.assertFalse(self.output.exists())

    def test_changed_receipt_refused(self):
        for key,value in [('path','/other'),('bytes',0),('fs_id',True),('sha256','b'*64),('token','PRIVATE')]:
            changed=dict(self.receipt);changed[key]=value
            with self.task.locked() as db:
                with db:db.execute('UPDATE verifications SET receipt=?',(encoded(changed),))
            with self.assertRaises(InputProblem):export_handoff(self.task,self.output)
            self.assertFalse(self.output.exists())

    def test_existing_file_and_symlink_never_overwritten(self):
        self.output.write_text('preserve')
        with self.assertRaises(FileExistsError):export_handoff(self.task,self.output)
        self.assertEqual(self.output.read_text(),'preserve')
        link=self.root/'link';link.symlink_to(self.output)
        with self.assertRaises(FileExistsError):export_handoff(self.task,link)
        self.assertEqual(self.output.read_text(),'preserve')

    def test_public_directory_refused(self):
        public=self.root/'public';public.mkdir();public.chmod(0o755)
        with self.assertRaises(InputProblem):export_handoff(self.task,public/'handoff.json')

    def test_missing_part_confirmation_cannot_export(self):
        with self.task.locked() as db:
            with db:
                db.execute("DELETE FROM operations WHERE operation='part'")
        with self.assertRaises(InputProblem):
            export_handoff(self.task, self.output)
        self.assertFalse(self.output.exists())

    def test_wrong_account_cannot_export(self):
        with self.task.locked() as db:
            with db:
                db.execute("UPDATE upload_context SET account_sha256=?", ("c" * 64,))
        with self.assertRaises(InputProblem):
            export_handoff(self.task, self.output)
        self.assertFalse(self.output.exists())

    def test_full_block_list_and_one_byte_tail_without_inventing_skipped_receipts(self):
        from fast_transfer.workflow import digest

        with self.task.locked() as db:
            manifest, settings, _ = self.task.context(db)
        entry = manifest["files"][0]
        entry["size"] = 1023 * settings["part_bytes"] + 1
        task = Task.create(self.root, manifest, max_file_bytes=4*1024**3)
        receipt = dict(self.receipt, bytes=entry["size"],
                       path=f"/apps/Xtransfer/mvp-validation/{task.job_id}/{entry['name']}")
        # Synthetic metadata only. No multi-GiB payload or remote accounts.
        seed_verification(task, receipt, "b"*64, blocks=["c"*32]*1023+["d"*32], required=[0, 1023])
        with task.locked() as db, db:
            session = json.loads(db.execute(
                "SELECT receipt FROM operations WHERE operation='precreate'").fetchone()[0])
            private = dict(receipt, session_sha256=digest(session))
            db.execute("UPDATE verifications SET receipt=?", (encoded(private),))
            tail = db.execute("SELECT receipt FROM operations WHERE part=1023").fetchone()[0]
            self.assertEqual(json.loads(tail)["bytes"], 1)
        export_handoff(task, self.output)
        self.assertNotIn("session_sha256", self.output.read_text())
        self.assertNotIn("fixture-session", self.output.read_text())
        session["hashes"][512] = "0" * 32
        with task.locked() as db, db:
            db.execute("UPDATE operations SET receipt=? WHERE operation='precreate'", (encoded(session),))
        with self.assertRaisesRegex(InputProblem, "handoff_upload_mismatch"):
            export_handoff(task, self.root/"wrong.json")
        self.assertFalse((self.root/"wrong.json").exists())
        self.assertEqual(task.view()["files"][0]["phase"], "manual_review")

    def test_legacy_commit_metadata_md5_is_not_the_content_hash(self):
        with self.task.locked() as db, db:
            commit = json.loads(db.execute(
                "SELECT receipt FROM operations WHERE operation='commit'").fetchone()[0])
            commit["md5"] = "e"*32
            db.execute("UPDATE operations SET receipt=? WHERE operation='commit'", (encoded(commit),))
        export_handoff(self.task, self.output)
        self.assertEqual(json.loads(self.output.read_bytes())["files"][0]["md5"], self.receipt["md5"])
