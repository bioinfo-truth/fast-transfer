"""Real exec/SIGKILL/re-exec recovery using synthetic durable cloud state."""
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import unittest

import test_task_upload as fixture
from fast_transfer.task import Task, encoded
from fast_transfer.intake import InputProblem
# This helper module contains no top-level execution.
sys.path.insert(0,str(Path(__file__).resolve().parent/'support'))
from task_upload_process_worker import save_cloud, load_cloud


class UploadProcessTests(unittest.TestCase):
    setUpClass=classmethod(lambda cls:fixture.TaskUploadTests.setUpClass())
    configure=fixture.TaskUploadTests.configure
    download=fixture.TaskUploadTests.download
    prepare=fixture.TaskUploadTests.prepare

    def setUp(self):
        fixture.TaskUploadTests.setUp(self)
        self.worker=Path(__file__).resolve().parent/'support/task_upload_process_worker.py'
        self.snapshot=self.root/'cloud.json';self.result=self.root/'result.json';self.proof=self.root/'proof.json'

    def start(self,checkpoint):
        return subprocess.Popen([sys.executable,'-I','-S','-B',str(self.worker),str(self.root),self.task.job_id,
                                 str(self.guard),str(self.snapshot),checkpoint,str(self.result),str(self.proof)],
                                stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                env={'PYTHONDONTWRITEBYTECODE':'1'},start_new_session=True)

    def kill_at(self,checkpoint,while_running=None):
        process=self.start(checkpoint)
        try:
            ready,_,_=select.select([process.stdout],[],[],20)
            self.assertTrue(ready,'worker did not reach checkpoint')
            marker=process.stdout.readline()
            if marker!=b'READY\n':
                out,err=process.communicate(timeout=10)
                self.fail('worker checkpoint failed: '+repr((marker,out,err)))
            self.assertIsNone(process.poll())
            if while_running is not None:
                while_running()
            os.kill(process.pid,signal.SIGKILL);process.wait(timeout=10)
            self.assertEqual(process.returncode,-signal.SIGKILL)
        finally:
            if process.poll() is None:
                os.killpg(process.pid,signal.SIGKILL);process.wait(timeout=10)
            process.stdout.close();process.stderr.close()

    def finish(self,mode='resume'):
        process=self.start(mode)
        try:
            out,err=process.communicate(timeout=30)
            self.assertEqual(process.returncode,0,repr((out,err)))
        finally:
            if process.poll() is None:
                os.killpg(process.pid,signal.SIGKILL);process.wait(timeout=10)
        result=json.loads(self.result.read_text());self.assertFalse(result['cloud_verified'])
        return load_cloud(self.snapshot)

    def test_kill_after_session_part_and_commit_confirmation_then_fresh_exec_resume(self):
        self.data={'fixture.fna':b'A'*(4*1024**2)+b'G'*123}
        for checkpoint in ('precreate:-1','part:0','commit:-1'):
            with self.subTest(checkpoint=checkpoint):
                self.configure();self.prepare();save_cloud(self.cloud,self.snapshot)
                self.kill_at(checkpoint)
                reopened=Task(self.root,self.task.job_id)
                self.assertEqual(reopened.view()['unknown_operations'],0)
                cloud=self.finish()
                for operation in ('directory','precreate','part:0','part:1','commit'):
                    self.assertEqual(cloud.events.count(operation),1,(checkpoint,cloud.events))
                self.assertEqual(reopened.view()['files'][0]['phase'],'test_cloud_verified')

    def test_kill_after_remote_commit_before_response_requires_read_only_inspection(self):
        self.prepare();save_cloud(self.cloud,self.snapshot);self.kill_at('unknown-commit')
        reopened=Task(self.root,self.task.job_id)
        self.assertEqual(reopened.view()['unknown_operations'],1)
        # Ordinary resume must stop without making another synthetic cloud call.
        process=self.start('resume')
        try:
            out,err=process.communicate(timeout=20)
        finally:
            if process.poll() is None:
                os.killpg(process.pid,signal.SIGKILL);process.wait(timeout=10)
        self.assertNotEqual(process.returncode,0)
        self.assertIn(b'task_unknown_operation_requires_inspection',err)
        cloud=load_cloud(self.snapshot)
        path=next(path for path,fid in cloud.by_path.items() if not cloud.rows[fid]['isdir'])
        self.proof.write_text(encoded({'job_id':self.task.job_id,'task_spec_sha256':reopened.view()['task_spec_sha256'],
                                      'path':path,'fs_id':cloud.by_path[path],'bytes':len(self.data['fixture.fna'])}))
        self.proof.chmod(0o600)
        cloud=self.finish('inspect')
        self.assertEqual(cloud.events.count('commit'),1);self.assertEqual(cloud.events.count('part:0'),1)
        self.assertEqual(cloud.events.count('readback'),1)
        self.assertEqual(reopened.view()['unknown_operations'],0)

    def test_sigusr1_during_part_returns_after_receipt_then_fresh_exec_resumes(self):
        self.data={'fixture.fna':b'A'*(4*1024**2)+b'G'*123}
        self.configure();self.prepare();save_cloud(self.cloud,self.snapshot)
        process=self.start('graceful-part')
        try:
            ready,_,_=select.select([process.stdout],[],[],20)
            self.assertTrue(ready,'worker did not enter part response')
            self.assertEqual(process.stdout.readline(),b'READY\n')
            self.assertIsNone(process.poll())
            os.kill(process.pid,signal.SIGUSR1)
            out,err=process.communicate(timeout=20)
            self.assertEqual(process.returncode,0,repr((out,err)))
        finally:
            if process.poll() is None:
                os.killpg(process.pid,signal.SIGKILL);process.wait(timeout=10)
            process.stdout.close();process.stderr.close()
        result=json.loads(self.result.read_text())
        self.assertEqual(result['status'],'paused');self.assertTrue(result['stop_confirmed'])
        reopened=Task(self.root,self.task.job_id)
        self.assertEqual(reopened.view()['unknown_operations'],0)
        cloud=load_cloud(self.snapshot)
        self.assertEqual(cloud.events.count('part:0'),1)
        self.assertEqual(cloud.events.count('part:1'),0);self.assertEqual(cloud.events.count('commit'),0)
        cloud=self.finish()
        for operation in ('directory','precreate','part:0','part:1','commit'):
            self.assertEqual(cloud.events.count(operation),1)
        self.assertEqual(reopened.view()['files'][0]['phase'],'test_cloud_verified')

    def test_kill_after_commit_then_account_full_only_reads_back(self):
        self.prepare()
        save_cloud(self.cloud, self.snapshot)
        self.kill_at('commit:-1')
        cloud = load_cloud(self.snapshot)
        events = list(cloud.events)
        cloud.free = 0
        save_cloud(cloud, self.snapshot)
        cloud = self.finish()
        self.assertEqual(cloud.events, events + ['readback'])
        self.assertEqual(self.task.view()['files'][0]['phase'], 'test_cloud_verified')

    def interrupted_retry(self, checkpoint):
        self.data = {'fixture.fna': b'A' * (4 * 1024**2) + b'G' * 123}
        self.configure()
        self.prepare()
        save_cloud(self.cloud, self.snapshot)
        self.kill_at('unknown-part')
        self.assertEqual(self.task.view()['recovery']['action'], 'review_one_time_part_retry')
        self.kill_at(checkpoint)
        cloud = load_cloud(self.snapshot)
        self.assertEqual(cloud.events.count('part:0'), 2)
        self.assertNotIn('commit', cloud.events)
        self.assertEqual(self.task.view()['unknown_operations'], 1)

    def recover_retry(self, code=0):
        root = Path(__file__).resolve().parents[1]
        launcher = root / 'launcher.py'
        # Exercise the actual isolated launcher when retesting a release.
        entry = [str(launcher), 'task'] if launcher.is_file() else [
            '-c', 'import runpy,sys;sys.path.insert(0,sys.argv.pop(1));'
                  'runpy.run_module("fast_transfer.task",run_name="__main__")', str(root)]
        before = self.snapshot.read_bytes()
        process = subprocess.run([
            sys.executable, '-ISB', *entry, '--tasks-dir', str(self.root),
            'recover-part-receipt', self.task.job_id, '--index', '0', '--part', '0',
            '--expected-account-sha256', fixture.ACCOUNT,
            '--approved-task-sha256', self.task.view()['task_spec_sha256']],
            capture_output=True, text=True, cwd=self.root, env={}, timeout=20)
        self.assertEqual(process.returncode, code, process.stdout + process.stderr)
        self.assertEqual(before, self.snapshot.read_bytes())
        self.assertNotIn(fixture.ACCOUNT, process.stdout)
        return json.loads(process.stdout)

    def test_kill_after_confirmed_retry_recover_locally_then_resume_once(self):
        self.interrupted_retry('confirmed-retry')
        self.assertEqual(self.task.view()['recovery']['action'], 'recover_part_receipt')
        for repeated in (False, True):
            result = self.recover_retry()
            self.assertEqual(result['status'], 'part_receipt_recovered')
            self.assertEqual(result['already_applied'], repeated)
            self.assertFalse(result['cloud_verified'] or result['delivered'] or result['remote_requests'])
        self.assertEqual(self.task.view()['recovery']['action'], 'resume_upload')
        cloud = self.finish()
        for op, expected in [('directory',1), ('precreate',1), ('part:0',2),
                             ('part:1',1), ('commit',1), ('readback',1)]:
            self.assertEqual(cloud.events.count(op), expected, cloud.events)
        self.assertEqual(self.task.view()['files'][0]['phase'], 'test_cloud_verified')

    def test_kill_during_retry_without_receipt_never_replays(self):
        self.interrupted_retry('unknown-retry')
        self.assertEqual(self.task.view()['recovery']['action'], 'manual_review')
        result = self.recover_retry(code=2)
        self.assertEqual(result['reason'], 'task_retry_receipt_unproven')
        self.assertEqual(self.task.view()['unknown_operations'], 1)
        self.assertEqual(load_cloud(self.snapshot).events.count('part:0'), 2)

    def test_other_download_waits_for_upload_exit_then_worker_slot_is_released(self):
        self.prepare()
        save_cloud(self.cloud,self.snapshot)
        other = Task.create(self.root,self.manifest)
        before = other.view()

        def while_running():
            with self.assertRaisesRegex(InputProblem, "task_worker_busy"):
                other.next_source(downloader=self.download)
            self.assertEqual(other.view(),before)

        self.kill_at("part:0",while_running=while_running)
        self.assertEqual(other.next_source(downloader=self.download)["status"], "source_verified")
        cloud = self.finish()
        self.assertEqual(cloud.events.count("part:0"), 1)
        self.assertEqual(cloud.events.count("commit"), 1)
