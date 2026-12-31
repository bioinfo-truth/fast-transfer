"""Account-wide and per-project gates exercised with the actual queue and workers."""

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

from test_ft_relay_delivery import RelayFixture, cli, dyn, queue, reserve, worker
from ft_public_worker import identity, InputProblem
import ft_account as account
import ft_cleanup as cleanup


def limits(peak, a, b):
    return dict(peak=peak * dyn.Mi, a=a, b=b)


def digest(data):
    return hashlib.sha256(data).hexdigest()


class Account(RelayFixture):
    def configure(self):
        self.pin = "a" * 64
        self.enterContext(patch.dict(os.environ, FT_STORAGE_PIN=self.pin))
        self.snapshot = dict(
            storage_pin=self.pin,
            tier="STANDARD",
            period_start=self.now - 1000,
            period_end=self.now + 120000,
            observed_at=self.now,
            valid_until=self.now + 9000,
            limit=limits(60, 2000, 3000),
            used=limits(5, 500, 200),
            other=limits(4, 200, 300),
            margin=limits(5, 300, 500),
            projects=dict(alpha=limits(46, 900, 1000), beta=limits(40, 800, 1000)),
        )
        self.ledger = self.root / "allowance.json"
        self.doc = {}
        self.claim = {}
        for project, url in zip(("alpha", "beta"), self.files):
            body = dict(
                project=project,
                request="approved-" + project,
                files=[
                    dict(
                        url=url,
                        size=len(self.files[url]),
                        sha256=digest(self.files[url]),
                        md5=hashlib.md5(self.files[url]).hexdigest(),
                    )
                ],
            )
            raw = json.dumps(body).encode()
            self.doc[url] = raw
            self.claim[url] = (project, body["request"], digest(raw))

    def register(self):
        account.install(self.root, self.snapshot)
        for url, raw in self.doc.items():
            account.approve(self.root, raw, self.claim[url][2])

    def submit(self, url):
        return queue.transfer(cli, url, claim=self.claim[url])

    def budget(self, url):
        return cli.transfer(url, None, "budget", claim=self.claim[url])

    def test_bind_without_order_and_idempotent_replay(self):
        self.register()
        original = self.ledger.read_bytes()
        self.assertEqual(self.budget(self.first)["a"], 1000)
        self.assertEqual(self.budget(self.first)["b"], 2000)
        self.assertEqual(self.budget(self.first)["available_peak"], 46 * dyn.Mi)
        self.assertEqual(self.budget(self.second)["available_peak"], 40 * dyn.Mi)
        self.assertFalse((self.root / (identity(self.first) + ".json")).exists())
        self.register()
        self.assertEqual(self.ledger.read_bytes(), original)
        self.assertNotIn(self.first, original.decode())
        cli.rpc.assert_not_called()
        receipt = self.submit(self.first)
        after = self.ledger.read_bytes()
        self.register()
        self.assertEqual(self.submit(self.first), receipt)
        self.assertEqual(self.ledger.read_bytes(), after)
        self.assertEqual(receipt["md5"], hashlib.md5(self.files[self.first]).hexdigest())
        self.assertTrue(receipt["gzip_verified"])
        self.assertEqual(self.cloud.puts[0][1], 1)
        self.assertEqual(len(self.cloud.puts), 2)

    def test_other_project_or_changed_request_no_network(self):
        self.register()
        project, request, sha = self.claim[self.first]
        for invalid in [
            None,
            ("beta", request, sha),
            (project, "forged", sha),
            (project, request, "0" * 64),
            self.claim[self.second],
        ]:
            result = cli.transfer(self.first, None, "budget", claim=invalid)
            self.assertEqual(result, dict(allowed=False, reason="not-reserved"))
            with self.assertRaisesRegex(InputProblem, "not-reserved"):
                cli.transfer(self.first, None, "auto", claim=invalid)
        with self.assertRaisesRegex(InputProblem, "direct-disabled"):
            cli.transfer(self.first, None, "direct", claim=self.claim[self.first])
        with self.assertRaisesRegex(InputProblem, "checksum-conflict"):
            cli.transfer(self.first, "0" * 64, "relay", claim=self.claim[self.first])
        raw = self.doc[self.first].replace(b"a.gz", b"new.gz")
        with self.assertRaisesRegex(InputProblem, "manifest-changed"):
            account.approve(self.root, raw, sha)
        with self.assertRaisesRegex(InputProblem, "request-conflict"):
            account.approve(self.root, raw, digest(raw))
        self.assertFalse(
            cli.transfer(
                "https://example.org/new.gz", None, "budget", claim=self.claim[self.first]
            )["allowed"]
        )
        worker.open_public.assert_not_called()
        cli.rpc.assert_not_called()

    def test_cross_project_receipt_is_private(self):
        self.register()
        self.submit(self.second)
        cli.inspect_delivery.reset_mock()
        for mode in ("auto", "status"):
            with self.assertRaisesRegex(InputProblem, "not-reserved"):
                cli.transfer(self.second, None, mode, claim=self.claim[self.first])
        with self.assertRaisesRegex(PermissionError, "not-reserved"):
            queue.transfer(cli, self.second, claim=self.claim[self.first])
        cli.inspect_delivery.assert_not_called()

    def test_shared_spend_and_parked_window(self):
        self.register()
        self.interrupt = True
        with self.assertRaisesRegex(InputProblem, "short-source"):
            self.submit(self.first)
        a, b = self.budget(self.first), self.budget(self.second)
        self.assertEqual(a["reason"], "retry-pending")
        self.assertEqual(a["retained_bytes"], len(self.files[self.first]))
        self.assertEqual(a["a"], b["a"])
        self.assertLess(a["a"], 1000)
        self.assertEqual(900 - a["project_a"], 1000 - a["a"])
        self.assertEqual(b["project_a"], 800)
        self.assertEqual(b["available_peak"], 46 * dyn.Mi - len(self.files[self.first]))
        self.assertEqual(self.submit(self.second)["state"], "complete")
        self.now += 301
        self.interrupt = False
        self.assertEqual(self.submit(self.first)["state"], "complete")
        a2, b2 = self.budget(self.first), self.budget(self.second)
        self.assertEqual(a2["retained_bytes"], 0)
        for k in ("a", "b"):
            self.assertEqual(a2[k], b2[k])
            self.assertLess(a2[k], a[k])
            self.assertEqual(
                self.snapshot["limit"][k]
                - self.snapshot["used"][k]
                - self.snapshot["other"][k]
                - self.snapshot["margin"][k]
                - a2[k],
                sum(
                    self.snapshot["projects"][p][k] - x["project_" + k]
                    for p, x in (("alpha", a2), ("beta", b2))
                ),
            )

    def test_stale_or_unknown_snapshot_and_changed_storage(self):
        for key in ("used", "other", "margin", "limit"):
            with self.assertRaisesRegex(InputProblem, "unknown-allowance"):
                account.install(self.root, dict(self.snapshot, **{key: None}))
        self.assertFalse(self.ledger.exists())
        self.register()
        with patch.dict(os.environ, FT_STORAGE_PIN="b" * 64):
            self.assertEqual(self.budget(self.first)["reason"], "storage-binding")
            with self.assertRaisesRegex(InputProblem, "storage-binding"):
                cleanup.sweep(self.root, lambda: (self.cloud, "fixture"), self.now, daily=True)
        self.now += 9000
        self.assertEqual(self.budget(self.first)["reason"], "budget-expired")
        with self.assertRaisesRegex(PermissionError, "budget-expired"):
            self.submit(self.first)
        cli.rpc.assert_not_called()

    def test_refresh_cannot_recredit_or_turn_legacy_renewal_into_authority(self):
        self.register()
        self.submit(self.first)
        before = self.budget(self.first)
        self.now += 100
        newer = dict(self.snapshot, observed_at=self.now, valid_until=self.now + 10000)
        account.install(self.root, newer)
        self.assertEqual(self.budget(self.first)["a"], before["a"])
        self.assertEqual(self.budget(self.first)["project_b"], before["project_b"])
        with self.assertRaisesRegex(InputProblem, "stale-snapshot"):
            account.install(self.root, self.snapshot)
        with self.assertRaisesRegex(InputProblem, "stale-renewal"):
            reserve.renew(
                previous_end=newer["valid_until"], byte_months=100000000, a=500, b=500, seconds=7200
            )

    def test_actual_period_rollover_preserves_original_upload(self):
        self.register()
        self.interrupt = True
        with self.assertRaisesRegex(InputProblem, "short-source"):
            self.submit(self.first)
        before = self.budget(self.first)
        self.now = self.snapshot["period_end"]
        self.assertEqual(self.budget(self.first)["reason"], "budget-expired")
        next_period = dict(
            self.snapshot,
            period_start=self.now,
            period_end=self.now + 200000,
            observed_at=self.now,
            valid_until=self.now + 10000,
        )
        with self.assertRaisesRegex(InputProblem, "pending-storage"):
            account.install(self.root, dict(next_period, limit=limits(42, 2000, 3000)))
        account.install(self.root, next_period)
        self.assertEqual(self.budget(self.first)["retained_bytes"], before["retained_bytes"])
        self.assertEqual(json.loads(self.ledger.read_bytes())["periods"][0]["a"], before["a"])
        self.interrupt = False
        self.submit(self.first)
        self.assertEqual(len(self.cloud.created), 1)
        self.assertEqual(len(self.cloud.puts), 2)

    def test_exhaustion_is_local_and_no_direct_fallback(self):
        self.snapshot["projects"]["alpha"]["a"] = 1
        self.register()
        self.assertEqual(self.budget(self.first)["reason"], "project-exhausted")
        with self.assertRaisesRegex(PermissionError, "project-exhausted"):
            self.submit(self.first)
        cli.rpc.assert_not_called()
        self.assertTrue(self.budget(self.second)["allowed"])
        self.now += 1
        account.install(
            self.root, dict(self.snapshot, observed_at=self.now, used=limits(5, 2000, 200))
        )
        self.assertEqual(self.budget(self.second)["reason"], "operations-exhausted")
        with self.assertRaisesRegex(PermissionError, "operations-exhausted"):
            self.submit(self.second)
        cli.rpc.assert_not_called()

    def test_competing_import_or_transfer_waits_for_shared_lock(self):
        self.register()
        original = self.ledger.read_bytes()
        with (self.root / "window.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.budget(self.first)["reason"], "reservation-busy")
            with self.assertRaisesRegex(PermissionError, "reservation-busy"):
                self.submit(self.first)
            with self.assertRaises(BlockingIOError):
                self.register()
            self.assertEqual(self.ledger.read_bytes(), original)
            cli.rpc.assert_not_called()

    def test_isolated_cli_snapshot_import_and_query(self):
        env = {"HOME": str(self.root), "FT_STORAGE_PIN": self.pin}
        scripts = Path(cli.__file__).parent

        def call(name, *args, code=0):
            result = subprocess.run(
                [sys.executable, "-IB", str(scripts / (name + ".py")), *args],
                capture_output=True,
                text=True,
                timeout=10,
                env=env,
            )
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertNotIn(self.pin, result.stdout)
            self.assertNotIn(self.first, result.stdout)
            return json.loads(result.stdout)

        now = int(time.clock_gettime(time.CLOCK_REALTIME))
        snapshot = self.root / "snapshot.json"
        snapshot.write_text(
            json.dumps(
                dict(
                    self.snapshot,
                    period_start=now - 10,
                    period_end=now + 10000,
                    observed_at=now,
                    valid_until=now + 7200,
                )
            )
        )
        manifest = self.root / "authorized.json"
        manifest.write_bytes(self.doc[self.first])
        self.assertTrue(call("ft_reserve", "--snapshot", snapshot)["updated"])
        project, request, sha = self.claim[self.first]
        self.assertEqual(
            call("ft_reserve", "--manifest", manifest, "--manifest-sha256", sha)["imported"], 1
        )
        self.assertTrue(
            call("ft_url", self.first, "--budget", "--claim", project, request, sha)["allowed"]
        )
        self.assertEqual(call("ft_url", self.first, "--budget", code=3)["reason"], "not-reserved")
        self.assertEqual(
            call("ft_url", self.first, "--status", "--claim", project, request, sha, code=3)[
                "state"
            ],
            "no-receipt",
        )

    def test_cleanup_and_lost_reply_spend_real_account_balance(self):
        self.register()
        self.cloud.list_objects_v2 = lambda **kw: {"IsTruncated": False}
        cleanup.sweep(self.root, lambda: (self.cloud, "bucket"), self.now, daily=True)
        self.assertEqual(self.budget(self.first)["a"], 998)
        self.cloud.list_objects_v2 = lambda **kw: (_ for _ in ()).throw(TimeoutError())
        with self.assertRaises(TimeoutError):
            cleanup.sweep(self.root, lambda: (self.cloud, "bucket"), self.now, daily=True)
        self.assertEqual(self.budget(self.first)["a"], 997)
        self.assertEqual(self.budget(self.first)["project_a"], 900)

    def test_no_account_snapshot_cannot_use_legacy_grant_by_claiming_a_project(self):
        reserve.reserve([self.first], 48 * dyn.Mi, 100, 100, 7200)
        self.assertEqual(self.budget(self.first)["reason"], "not-reserved")
        with self.assertRaisesRegex(InputProblem, "legacy-allocation"):
            account.install(self.root, self.snapshot)
        self.assertTrue(cli.transfer(self.first, None, "budget")["allowed"])
        cli.rpc.assert_not_called()

    def test_failed_import_is_atomic(self):
        self.register()
        before = self.ledger.read_bytes()
        data = json.loads(self.doc[self.first])
        data["request"] = "new"
        data["files"].insert(0, dict(url="https://example.org/more", size=10))
        raw = json.dumps(data).encode()
        with self.assertRaisesRegex(InputProblem, "job-already-bound"):
            account.approve(self.root, raw, digest(raw))
        self.assertEqual(self.ledger.read_bytes(), before)
