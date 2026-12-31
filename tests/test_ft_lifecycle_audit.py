"""Two observations with server time and injected read-only storage. No R2 connection."""

from datetime import datetime, timezone
from email.utils import formatdate
import json
import unittest
from unittest.mock import Mock

from scripts import ft_cleanup as gc
import ft_lifecycle_audit as audit


class Missing(Exception):
    def __init__(self, code, metadata):
        self.response = dict(Error={"Code": code}, ResponseMetadata=metadata)


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.start = self.now = 1798682919
        self.run_id = "a" * 32
        self.bucket = "synthetic-bucket"
        self.charge = Mock(return_value=True)
        samples = {
            role: dict(
                prefix=prefix,
                rule=role if role != "control" else None,
                upload_id=role + "+/=",
                object_etag='"object"',
                part_etag='"part"',
            )
            for role, prefix in zip(audit.ROLES, (gc.PREFIX, "old/", "outside/"))
        }
        self.plan = dict(run=self.run_id, bucket=self.bucket, samples=samples)
        self.approved = audit.digest(self.plan)
        self.calls = []
        self.gone = set()
        self.edit = lambda role, response: None
        self.alias = False
        self.error = {}
        self.baseline = self.pin = None

    def observe(self):
        return audit.observe(
            self,
            self.bucket,
            self.plan,
            approved_sha256=self.approved,
            charge=self.charge,
            baseline=self.baseline,
            baseline_sha256=self.pin,
        )

    def metadata(self, status=200):
        return dict(HTTPStatusCode=status, HTTPHeaders={"date": formatdate(self.now, usegmt=True)})

    def read(self, method, Bucket, *, Prefix=None, Key=None, UploadId=None):
        self.assertEqual(Bucket, self.bucket)
        self.assertEqual(len(self.calls) + 1, self.charge.call_count)
        self.calls.append(method)
        scope = Prefix or Key.rsplit("/", 1)[0] + "/"
        role, row = next(
            (k, r)
            for k, r in self.plan["samples"].items()
            if scope == r["prefix"] + "lifecycle-probe-" + self.run_id + "/"
        )
        gone = role in self.gone
        written = datetime.fromtimestamp(self.start - 10, timezone.utc)
        obj = dict(Key=scope + "object", Size=1, ETag='"object"', LastModified=written)
        uid = row["upload_id"]
        alias = "alias-" + uid if self.alias else uid
        upload = dict(
            Key=scope + "multipart", UploadId=alias, StorageClass="STANDARD", Initiated=written
        )
        if method == "objects":
            result = dict(
                Name=Bucket, Prefix=scope, IsTruncated=False, Contents=[] if gone else [obj]
            )
        elif method == "uploads":
            result = dict(
                Bucket=Bucket, Prefix=scope, IsTruncated=False, Uploads=[] if gone else [upload]
            )
        elif method == "head":
            self.assertEqual(Key, obj["Key"])
            if gone:
                raise Missing(self.error.get(method, "404"), self.metadata(404))
            result = dict(
                ETag='"object"',
                ContentLength=1,
                LastModified=written,
                Metadata={"probe": self.run_id},
            )
            if role != "control":
                date = formatdate(self.start - 10 + audit.INTERVAL, usegmt=True)
                result["Expiration"] = f'expiry-date="{date}", rule-id="{role}"'
        else:
            self.assertEqual(Key, upload["Key"])
            self.assertIn(UploadId, (uid, alias))
            if gone:
                raise Missing(self.error.get(method, "NoSuchUpload"), self.metadata(404))
            result = dict(
                Key=Key,
                UploadId=UploadId,
                IsTruncated=False,
                Parts=[dict(PartNumber=1, ETag='"part"', Size=1, LastModified=written)],
            )
        result["ResponseMetadata"] = self.metadata()
        self.edit(role, result)
        return result

    def list_objects_v2(self, **args):
        return self.read("objects", **args)

    def list_multipart_uploads(self, **args):
        return self.read("uploads", **args)

    def head_object(self, **args):
        return self.read("head", **args)

    def list_parts(self, **args):
        return self.read("parts", **args)

    def prepare(self):
        self.baseline = json.loads(json.dumps(self.observe()))
        self.pin = audit.digest(self.baseline)
        self.assertEqual(self.baseline["check_after"], self.start + audit.INTERVAL)
        self.now = self.baseline["check_after"]
        self.gone.update(("window", "legacy"))

    def test_two_rounds_check_controls_and_redact_receipts(self):
        self.prepare()
        result = self.observe()
        self.assertEqual(result["state"], "absence-observed")
        self.assertFalse(result["natural_expiry_verified"])
        self.assertEqual(result["baseline_sha256"], self.pin)
        self.assertEqual(result["evidence"]["control"], self.baseline["evidence"]["control"])
        for secret in (self.run_id, self.bucket, "legacy+/=", "outside/"):
            self.assertNotIn(secret, json.dumps([self.baseline, result]))
        self.assertEqual(len(self.calls), 24)
        self.assertEqual(sum(c.kwargs["a"] for c in self.charge.call_args_list), 18)
        self.assertEqual(sum(c.kwargs["b"] for c in self.charge.call_args_list), 6)

    def test_alias_requires_both_handles_and_fresh_original(self):
        self.alias = True
        self.prepare()
        self.assertEqual(self.calls.count("parts"), 9)
        self.observe()
        self.assertEqual(self.calls.count("parts"), 14)

    def test_bad_alias_does_not_prove_upload(self):
        self.alias = True

        def change(role, result):
            if result.get("UploadId", "").startswith("alias-"):
                result["Parts"][0]["ETag"] = '"other"'

        self.edit = change
        with self.assertRaisesRegex(audit.InputProblem, "probe-part"):
            self.observe()

    def test_deny_before_next_query_including_mid_batch(self):
        self.charge.side_effect = [True, True, False]
        with self.assertRaisesRegex(audit.InputProblem, "probe-budget"):
            self.observe()
        self.assertEqual(self.calls, ["objects", "uploads"])

    def test_changed_plan_and_overlapping_control_stop_before_query(self):
        self.plan["samples"]["control"]["prefix"] = gc.PREFIX + "other/"
        with self.assertRaisesRegex(audit.InputProblem, "probe-approval"):
            self.observe()
        self.approved = audit.digest(self.plan)
        with self.assertRaisesRegex(audit.InputProblem, "probe-scope"):
            self.observe()
        self.assertFalse(self.calls)

    def test_early_check_and_edited_baseline_not_accepted(self):
        self.prepare()
        self.now -= 1
        with self.assertRaisesRegex(audit.InputProblem, "probe-too-early"):
            self.observe()
        self.baseline["check_after"] -= 1
        before = list(self.calls)
        with self.assertRaisesRegex(audit.InputProblem, "probe-baseline"):
            self.observe()
        self.assertEqual(self.calls, before)

    def test_absence_requires_both_lists_head_and_original_upload(self):
        self.prepare()
        for method, code in (("parts", "404"), ("head", "NoSuchBucket")):
            self.error = {method: code}
            with self.assertRaisesRegex(audit.InputProblem, "probe-read-unconfirmed"):
                self.observe()
        self.error.clear()
        self.gone.remove("legacy")
        with self.assertRaisesRegex(audit.InputProblem, "probe-inventory"):
            self.observe()

    def test_missing_or_replaced_outside_control_fails(self):
        self.prepare()
        self.gone.add("control")
        with self.assertRaisesRegex(audit.InputProblem, "probe-inventory"):
            self.observe()
        self.gone.remove("control")

        def replace(role, result):
            if role == "control" and "Parts" in result:
                result["Parts"][0]["LastModified"] = datetime.fromtimestamp(self.now, timezone.utc)

        self.edit = replace
        with self.assertRaisesRegex(audit.InputProblem, "probe-control-changed"):
            self.observe()

    def test_truncated_inventory_and_expiration_on_control_are_inconclusive(self):
        self.edit = lambda role, row: row.update(IsTruncated=True)
        with self.assertRaisesRegex(audit.InputProblem, "probe-inventory"):
            self.observe()

        def rule(role, row):
            if role == "control" and "Metadata" in row:
                row["Expiration"] = "unexpected"

        self.edit = rule
        with self.assertRaisesRegex(audit.InputProblem, "probe-control-rule"):
            self.observe()

    def test_expiration_must_match_approved_rule_and_72_hours(self):
        for offset, rule in ((-1, "window"), (1, "window"), (0, "unrelated")):

            def wrong(role, row):
                if role == "window" and "Expiration" in row:
                    date = formatdate(self.start - 10 + audit.INTERVAL + offset, usegmt=True)
                    row["Expiration"] = f'expiry-date="{date}", rule-id="{rule}"'

            self.edit = wrong
            with self.subTest(offset=offset, rule=rule):
                with self.assertRaisesRegex(audit.InputProblem, "probe-(deadline|rule)"):
                    self.observe()

    def test_read_timeout_never_confirms_absence_or_retries_automatically(self):
        self.prepare()
        self.head_object = Mock(side_effect=TimeoutError("private provider details"))
        with self.assertRaisesRegex(audit.InputProblem, "probe-read-unconfirmed") as problem:
            self.observe()
        self.head_object.assert_called_once()
        self.assertNotIn("private", str(problem.exception))
        self.assertEqual(self.charge.call_count, 15)
