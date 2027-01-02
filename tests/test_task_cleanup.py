"""Local deletion tests use only synthetic temporary files/records."""
import hashlib
import json
import os
import signal
import select
from pathlib import Path
import tempfile
import unittest

from fast_transfer.intake import InputProblem
from support.task_verification import seed_verification
from fast_transfer.task import Task, encoded
from fast_transfer.task_cleanup import cleanup_file
from fast_transfer.task_handoff import export_handoff
from fast_transfer.upload_stage import StageFailure


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.root.chmod(0o700)
        manifest=json.loads((Path(__file__).resolve().parents[1]/'examples/ncbi-ecoli/manifest.json').read_text())
        self.data=b'synthetic source';entry=manifest['files'][0];entry['size']=len(self.data)
        entry['md5']=hashlib.md5(self.data).hexdigest();entry['sha256']=hashlib.sha256(self.data).hexdigest()
        self.task=Task.create(self.root,manifest);self.task.file_root(0).mkdir(mode=0o700)
        self.path=self.task.source_path(0,entry);self.path.write_bytes(self.data)
        self.other=self.task.file_root(0)/'keep-receipt';self.other.write_bytes(b'keep')
        receipt={'path':'/apps/Xtransfer/mvp-validation/'+self.task.job_id+'/'+entry['name'],
                 'fs_id':123,'bytes':entry['size'],'md5':entry['md5'],'sha256':entry['sha256']}
        seed_verification(self.task, receipt, 'a'*64)


    def test_cleanup_retains_records_and_handoff_then_idempotent(self):
        result=cleanup_file(self.task,0)
        self.assertFalse(self.path.exists());self.assertFalse(result['cloud_deleted'])
        self.assertEqual(self.other.read_bytes(),b'keep')
        self.assertEqual(self.task.view()['files'][0]['phase'],'cleaned')
        export_handoff(self.task,self.root/'handoff.json')
        self.assertEqual(cleanup_file(self.task,0)['status'],'cleaned')

    def test_after_unlink_interruption_recovers(self):
        def stop(stage):
            if stage=='payload_removed':raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):cleanup_file(self.task,0,checkpoint_hook=stop)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.task.view()['files'][0]['phase'],'cloud_verified')
        self.assertEqual(cleanup_file(self.task,0)['status'],'cleaned')

    def test_before_unlink_interruption_recovers(self):
        def stop(stage):raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):cleanup_file(self.task,0,checkpoint_hook=stop)
        self.assertTrue(self.path.exists());cleanup_file(self.task,0)

    def test_changed_payload_or_hardlink_preserved(self):
        self.path.write_bytes(b'X'*len(self.data))
        with self.assertRaises((InputProblem,StageFailure)):cleanup_file(self.task,0)
        self.assertTrue(self.path.exists())
        self.path.write_bytes(self.data);os.link(self.path,self.root/'hardlink')
        with self.assertRaises(InputProblem):cleanup_file(self.task,0)
        self.assertTrue(self.path.exists())

    def test_fixture_unknown_and_unverified_refused(self):
        for kind,phase in [('test-fixture','test_cloud_verified'),('official-api','uploading')]:
            with self.task.locked() as db:
                with db:
                    db.execute('UPDATE upload_context SET kind=?',(kind,))
                    db.execute('UPDATE files SET phase=?',(phase,))
            with self.assertRaises(InputProblem):cleanup_file(self.task,0)
            self.assertTrue(self.path.exists())
        with self.task.locked() as db:
            with db:
                db.execute("UPDATE files SET phase='cloud_verified'")
                db.execute("UPDATE operations SET outcome='unknown',receipt=NULL WHERE operation='commit'")
        with self.assertRaises(InputProblem):cleanup_file(self.task,0)
        self.assertTrue(self.path.exists())

    def test_missing_without_intent_and_reappeared_payload_refused(self):
        self.path.unlink()
        with self.assertRaises(InputProblem):cleanup_file(self.task,0)
        self.path.write_bytes(self.data);cleanup_file(self.task,0)
        self.path.write_bytes(self.data)
        with self.assertRaises(InputProblem):cleanup_file(self.task,0)
        self.assertTrue(self.path.exists())

    def test_payload_swap_after_intent_preserved(self):
        def swap(stage):
            if stage=='intent_saved':
                self.path.rename(self.root/'original')
                self.path.write_bytes(self.data)
        with self.assertRaises(InputProblem):cleanup_file(self.task,0,checkpoint_hook=swap)
        self.assertEqual(self.path.read_bytes(),self.data)

    def test_sigkill_after_unlink_reopens_and_finishes_without_deleting_other_file(self):
        read_fd,write_fd=os.pipe()
        child=os.fork()
        if child==0:
            os.close(read_fd)
            def pause(stage):
                if stage=='payload_removed':
                    os.write(write_fd,b'R')
                    while True:signal.pause()
            try:cleanup_file(self.task,0,checkpoint_hook=pause)
            finally:os._exit(3)
        os.close(write_fd)
        try:
            ready,_,_=select.select([read_fd],[],[],10)
            self.assertTrue(ready,'child did not reach unlink checkpoint')
            self.assertEqual(os.read(read_fd,1),b'R')
            os.kill(child,signal.SIGKILL)
            _,status=os.waitpid(child,0);child=None
            self.assertTrue(os.WIFSIGNALED(status))
            reopened=Task(self.root,self.task.job_id)
            self.assertEqual(cleanup_file(reopened,0)['status'],'cleaned')
            self.assertEqual(self.other.read_bytes(),b'keep')
        finally:
            os.close(read_fd)
            if child is not None:
                try:os.kill(child,signal.SIGKILL)
                except ProcessLookupError:pass
                os.waitpid(child,0)

    def test_commit_object_mismatch_never_removes_local_payload(self):
        with self.task.locked() as db:
            value = json.loads(db.execute("SELECT receipt FROM verifications").fetchone()[0])
            with db:
                db.execute("UPDATE verifications SET receipt=?", (encoded(dict(value, fs_id=777)),))
        with self.assertRaises(InputProblem):
            cleanup_file(self.task, 0)
        self.assertEqual(self.path.read_bytes(), self.data)

    def test_skipped_block_rechecked_even_for_old_readbacks(self):
        step = 4 * 1024**2
        data = b"x" * step + b"!"
        with self.task.locked() as db:
            manifest, _, _ = self.task.context(db)
        entry = manifest["files"][0]
        entry.update(size=len(data), md5=hashlib.md5(data).hexdigest(),
                     sha256=hashlib.sha256(data).hexdigest())
        task = Task.create(self.root, manifest)
        task.file_root(0).mkdir(mode=0o700)
        path = task.source_path(0, entry)
        path.write_bytes(data)
        receipt = dict(path=f"/apps/Xtransfer/mvp-validation/{task.job_id}/{entry['name']}",
                       fs_id=123, bytes=len(data), md5=entry["md5"], sha256=entry["sha256"])
        blocks = [hashlib.md5(chunk).hexdigest() for chunk in (data[:step], data[step:])]
        seed_verification(task, receipt, "a"*64, blocks=blocks, required=[1])
        with task.locked() as db, db:
            session = db.execute("SELECT receipt FROM operations WHERE operation='precreate'").fetchone()[0]
            changed = json.loads(session)
            changed["hashes"][0] = "0" * 32
            db.execute("UPDATE operations SET receipt=? WHERE operation='precreate'", (encoded(changed),))
        with self.assertRaisesRegex(InputProblem, "cleanup_source_changed"):
            cleanup_file(task, 0)
        self.assertEqual(path.read_bytes(), data)
        with task.locked() as db, db:
            db.execute("UPDATE operations SET receipt=? WHERE operation='precreate'", (session,))
        self.assertEqual(cleanup_file(task, 0)["status"], "cleaned")
        self.assertFalse(path.exists())
        self.assertTrue(self.path.exists())
