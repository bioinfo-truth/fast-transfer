"""One explicit replay, actual SDK encoding and synthetic lost responses."""
import json
import unittest
from unittest.mock import patch

import test_task_upload as fixture
from fast_transfer.space import SpaceProblem
from fast_transfer.task_retry import recover_part_receipt, retry_unknown_part
from fast_transfer.task_upload import UploadContext
from fast_transfer.task import Task, encoded
from fast_transfer.upload_stage import StageFailure


class PartRetryTests(unittest.TestCase):
    setUpClass=classmethod(lambda cls:fixture.TaskUploadTests.setUpClass())
    configure=fixture.TaskUploadTests.configure
    download=fixture.TaskUploadTests.download
    prepare=fixture.TaskUploadTests.prepare
    factory=fixture.TaskUploadTests.factory
    run_upload=fixture.TaskUploadTests.run_upload
    count=fixture.TaskUploadTests.count
    def setUp(self):
        fixture.TaskUploadTests.setUp(self)
        self.data={'fixture.fna':b'A'*(4*1024**2)+b'C'*123};self.configure();self.prepare()
    def lose_part_response(self,part=0):
        exchange=fixture.MemoryAPI.exchange
        def lose(client,req):
            reply=exchange(client,req)
            if req.purpose=='upload' and int(req.params['partseq'])==part:raise StageFailure('http_io_failure')
            return reply
        with patch.object(fixture.MemoryAPI,'exchange',lose):
            with self.assertRaisesRegex(StageFailure,'http_io_failure'):self.run_upload()
        self.assertEqual(self.task.view()['unknown_operations'],1)
    def retry(self,part=0,**kw):
        return retry_unknown_part(self.task,self.factory,fixture.ACCOUNT,part,
            approved_task_spec_sha256=self.task.view()['task_spec_sha256'],**kw)
    def test_retry_checks_saved_part_indices_before_backend_access(self):
        self.lose_part_response()
        with self.task.locked() as db, db:
            row = db.execute("SELECT receipt FROM operations WHERE operation='precreate'").fetchone()
            receipt = dict(json.loads(row[0]), required=[False, 1])
            db.execute("UPDATE operations SET receipt=? WHERE operation='precreate'", (json.dumps(receipt),))
        before = self.factory_calls
        with self.assertRaisesRegex(StageFailure, 'task_upload_state_invalid'):
            self.retry()
        self.assertEqual(self.factory_calls, before)

    def test_quota_loss_prevents_replay_without_spending_attempt(self):
        self.lose_part_response()
        self.cloud.free = len(self.data['fixture.fna'])-1
        with self.assertRaisesRegex(StageFailure, 'quota_insufficient'):
            self.retry()
        self.assertEqual(self.count('part:0'), 1)
        self.cloud.free += 1
        self.assertEqual(self.retry()['status'], 'part_retry_confirmed')
        self.assertEqual(self.count('part:0'), 2)

    def test_one_replay_preserves_original_unknown_then_normal_resume(self):
        self.lose_part_response();sessions=list(self.cloud.sessions)
        result=self.retry();self.assertEqual(result['status'],'part_retry_confirmed')
        self.assertFalse(result['cloud_verified']);self.assertEqual(self.task.view()['unknown_operations'],0)
        self.assertEqual(list(self.cloud.sessions),sessions)
        with self.task.locked() as db:
            row=db.execute('SELECT * FROM part_retry_attempts').fetchone()
            original=json.loads(row['original_unknown'])
            self.assertEqual(original['outcome'],'unknown');self.assertIsNone(original['receipt'])
            self.assertEqual(row['outcome'],'confirmed');self.assertEqual(json.loads(row['receipt'])['part'],0)
        self.assertEqual(self.count('part:0'),2);self.assertEqual(self.count('commit'),0)
        self.task=Task(self.root,self.task.job_id);self.run_upload()
        self.assertEqual(self.count('part:0'),2);self.assertEqual(self.count('part:1'),1)
        self.assertEqual(self.count('directory'),1);self.assertEqual(self.count('precreate'),1)
        self.assertEqual(self.count('commit'),1)
        calls=self.factory_calls
        with self.assertRaisesRegex(StageFailure,'requires_one_unknown'):self.retry()
        self.assertEqual(self.factory_calls,calls)
    def test_failed_retry_is_consumed_and_never_loops(self):
        self.lose_part_response();exchange=fixture.MemoryAPI.exchange
        def lose_again(client,req):
            reply=exchange(client,req)
            if req.purpose=='upload':raise StageFailure('http_io_failure')
            return reply
        with patch.object(fixture.MemoryAPI,'exchange',lose_again):
            with self.assertRaisesRegex(StageFailure,'http_io_failure'):self.retry()
        calls=self.factory_calls
        with self.assertRaisesRegex(StageFailure,'already_attempted'):self.retry()
        self.assertEqual(self.factory_calls,calls);self.assertEqual(self.count('part:0'),2)
        self.assertEqual(self.task.view()['unknown_operations'],1)
        with self.task.locked() as db:
            self.assertEqual(db.execute('SELECT outcome FROM part_retry_attempts').fetchone()[0],'unknown')
    def test_final_part_is_rejected_before_factory(self):
        self.lose_part_response(1);calls=self.factory_calls
        with self.assertRaisesRegex(StageFailure,'nonfinal'):self.retry(1)
        self.assertEqual(self.factory_calls,calls)
    def test_commit_unknown_is_never_replayed(self):
        self.cloud.drop_commit=True
        with self.assertRaises(StageFailure):self.run_upload()
        calls=self.factory_calls
        with self.assertRaisesRegex(StageFailure,'requires_one_unknown'):self.retry()
        self.assertEqual(self.factory_calls,calls);self.assertEqual(self.count('commit'),1)
    def test_changed_source_rejected_before_factory(self):
        self.lose_part_response();calls=self.factory_calls
        self.task.source_path(0,self.manifest['files'][0]).write_bytes(b'X'*len(self.data['fixture.fna']))
        with self.assertRaisesRegex(StageFailure,'source_changed'):self.retry()
        self.assertEqual(self.factory_calls,calls);self.assertEqual(self.count('part:0'),1)
    def test_wrong_scope_or_account_never_reaches_factory(self):
        self.lose_part_response();calls=self.factory_calls
        with self.assertRaisesRegex(StageFailure,'scope_invalid'):
            retry_unknown_part(self.task,self.factory,fixture.ACCOUNT,0,approved_task_spec_sha256='0'*64)
        with self.assertRaisesRegex(StageFailure,'identity_changed'):
            retry_unknown_part(self.task,self.factory,'0'*64,0,approved_task_spec_sha256=self.task.view()['task_spec_sha256'])
        self.assertEqual(self.factory_calls,calls)

    def test_wrong_session_intent_rejects_retry_before_lookup_or_consuming_attempt(self):
        self.lose_part_response()
        with self.task.locked() as db, db:
            db.execute("UPDATE operations SET intent_sha256=? WHERE operation='precreate'", ('0'*64,))
        calls = self.factory_calls
        with self.assertRaisesRegex(StageFailure, 'task_upload_state_invalid'):
            self.retry()
        self.assertEqual(self.factory_calls, calls)
        self.assertEqual(self.count('part:0'), 1)
        self.assertEqual(self.task.view()['unknown_operations'], 1)

    def interrupt_after_receipt(self):
        self.lose_part_response()
        self.spec = self.task.view()['task_spec_sha256']
        original = UploadContext.metadata_write
        post_writes = 0

        def guard(context):
            nonlocal post_writes
            if self.count('part:0') == 2:
                post_writes += 1
                if post_writes == 2:
                    raise SpaceProblem('disk_budget_exceeded')
            return original(context)

        with patch.object(UploadContext, 'metadata_write', guard):
            with self.assertRaisesRegex(SpaceProblem, 'disk_budget_exceeded'):
                self.retry()
        self.assertEqual(self.task.view()['recovery']['action'], 'recover_part_receipt')
        with self.task.locked() as db:
            return dict(db.execute('SELECT * FROM part_retry_attempts').fetchone())

    def recover(self, index=0, account=fixture.ACCOUNT, spec=None):
        return recover_part_receipt(self.task, index, account, 0,
                                    approved_task_spec_sha256=spec or self.spec)

    def test_disk_guard_after_confirmation_keeps_audit_and_never_refunds_attempt(self):
        attempt = self.interrupt_after_receipt()
        events, calls = list(self.cloud.events), self.factory_calls
        with patch.object(UploadContext, 'metadata_write', side_effect=SpaceProblem('disk_budget_exceeded')):
            with self.assertRaisesRegex(SpaceProblem, 'disk_budget_exceeded'):
                self.recover()
        self.assertEqual(self.task.view()['unknown_operations'], 1)
        with self.assertRaisesRegex(StageFailure, 'already_attempted'):
            self.retry()
        self.assertFalse(self.recover()['already_applied'])
        self.assertTrue(self.recover()['already_applied'])
        with self.task.locked() as db:
            self.assertEqual(dict(db.execute('SELECT * FROM part_retry_attempts').fetchone()), attempt)
        self.assertEqual((self.cloud.events, self.factory_calls), (events, calls))
        self.run_upload()
        self.assertEqual(self.count('part:0'), 2)
        self.assertEqual(self.count('commit'), 1)

    def test_unbound_malformed_or_inconsistent_receipts_cannot_be_applied(self):
        attempt = self.interrupt_after_receipt()
        events = list(self.cloud.events)
        legacy = json.loads(attempt['intent'])
        del legacy['retry_binding_sha256']
        receipt = json.loads(attempt['receipt'])
        for field, value, manual in [
            ('intent', encoded(legacy), True), ('intent', 'null', True), ('intent', '{', True),
            ('request_sha256', '0'*64, False), ('original_unknown', '{}', False),
            ('receipt', encoded(dict(receipt, md5='0'*32)), False),
            ('receipt', encoded(dict(receipt, bytes=1)), True),
            ('receipt', encoded(dict(receipt, part=False)), True),
        ]:
            with self.subTest(field=field, value=value):
                sql = 'UPDATE part_retry_attempts SET '+field+'=?'
                with self.task.locked() as db, db:
                    db.execute(sql, (value,))
                try:
                    if manual:
                        self.assertEqual(self.task.view()['recovery']['action'], 'manual_review')
                    with self.assertRaisesRegex(StageFailure, 'task_retry_receipt_unproven'):
                        self.recover()
                    self.assertEqual(self.task.view()['unknown_operations'], 1)
                finally:
                    with self.task.locked() as db, db:
                        db.execute(sql, (attempt[field],))
        with self.task.locked() as db, db:
            saved = db.execute("SELECT receipt FROM operations WHERE operation='precreate'").fetchone()[0]
            changed = dict(json.loads(saved), uploadid='SYNTHETIC-other')
            db.execute("UPDATE operations SET receipt=? WHERE operation='precreate'", (encoded(changed),))
        with self.assertRaisesRegex(StageFailure, 'task_retry_receipt_unproven'):
            self.recover()
        self.assertEqual(self.task.view()['unknown_operations'], 1)
        self.assertEqual(self.cloud.events, events)

    def test_receipt_recovery_requires_exact_scope_and_unchanged_source(self):
        self.interrupt_after_receipt()
        events = list(self.cloud.events)
        for kwargs, reason in [({'index':1}, 'scope_invalid'), ({'spec':'0'*64}, 'scope_invalid'),
                               ({'account':'0'*64}, 'identity_changed')]:
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(StageFailure, reason):
                self.recover(**kwargs)
        self.task.source_path(0, self.manifest['files'][0]).write_bytes(b'X'*len(self.data['fixture.fna']))
        with self.assertRaisesRegex(StageFailure, 'source_changed'):
            self.recover()
        self.assertEqual(self.task.view()['unknown_operations'], 1)
        self.assertEqual(self.cloud.events, events)
