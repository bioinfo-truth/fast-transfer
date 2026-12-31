"""Account and project operation limits after a same-period refresh."""

from copy import deepcopy
import json
import unittest
from unittest.mock import patch

import test_ft_account as shared
import ft_account as account
from ft_public_worker import InputProblem, identity, save


class SnapshotRefresh(unittest.TestCase):
    def setUp(self):
        self.env = env = shared.Account()
        self.addCleanup(env.doCleanups)
        env.setUp()
        env.register()
        self.snapshot = deepcopy(env.snapshot)
        self.alpha = env.first
        self.beta = env.second

    def ledger(self):
        return json.loads(self.env.ledger.read_bytes())

    def spend(self, url, a, b):
        with account.edit(self.env.root):
            budget = shared.dyn.Budget(identity(url), claim=self.env.claim[url])
            budget.spend(a=a, b=b)

    def refresh(self):
        self.env.now += 1
        self.snapshot["observed_at"] = self.env.now
        return account.install(self.env.root, self.snapshot)

    def test_lower_project_ceiling_preserves_spent_and_does_not_affect_other_project(self):
        self.spend(self.alpha, 20, 12)
        self.snapshot["projects"]["alpha"].update(a=60, b=40)
        self.refresh()
        first = self.env.budget(self.alpha)
        self.assertEqual((first["project_a"], first["project_b"]), (40, 28))
        self.assertEqual((first["a"], first["b"]), (980, 1988))
        self.assertEqual(self.env.budget(self.beta)["project_a"], 800)
        self.snapshot["projects"]["alpha"].update(a=31, b=22)
        self.refresh()
        with self.assertRaisesRegex(PermissionError, "project-exhausted"):
            self.env.submit(self.alpha)
        shared.cli.rpc.assert_not_called()
        self.assertEqual(self.env.submit(self.beta)["state"], "complete")

    def test_other_reservations_and_margin_cannot_reimburse_pending_charges(self):
        self.spend(self.alpha, 20, 12)
        self.snapshot["other"]["a"] += 970
        self.snapshot["margin"]["b"] += 1980
        result = self.refresh()
        self.assertEqual((result["remaining"]["a"], result["remaining"]["b"]), (10, 8))
        for url in (self.alpha, self.beta):
            self.assertEqual(self.env.budget(url)["reason"], "operations-exhausted")
            with self.assertRaisesRegex(PermissionError, "operations-exhausted"):
                self.env.submit(url)
        shared.cli.rpc.assert_not_called()
        self.assertFalse(self.env.cloud.created)

    def test_partial_and_full_billing_updates_neither_refund_nor_double_charge(self):
        self.spend(self.alpha, 20, 12)
        self.snapshot["limit"].update(a=1500, b=2000)
        for used_a, used_b in [(510, 205), (520, 212), (500, 200)]:
            self.snapshot["used"].update(a=used_a, b=used_b)
            self.refresh()
            self.assertEqual((self.ledger()["a"], self.ledger()["b"]), (480, 988))
        self.snapshot["used"].update(a=600, b=300)
        self.refresh()
        self.spend(self.beta, 3, 4)
        self.snapshot["other"].update(a=240, b=350)
        self.refresh()
        self.assertEqual((self.ledger()["a"], self.ledger()["b"]), (357, 846))
        self.assertEqual(self.env.budget(self.beta)["project_a"], 797)

    def test_no_phantom_spend_when_limits_rise_and_fall(self):
        self.spend(self.alpha, 20, 12)
        self.snapshot["limit"]["a"] += 900
        self.snapshot["projects"]["alpha"]["a"] += 400
        self.refresh()
        self.assertEqual(self.ledger()["a"], 980)
        self.assertEqual(self.env.budget(self.alpha)["project_a"], 880)
        self.spend(self.alpha, 5, 4)
        self.snapshot["limit"]["a"] -= 1000
        self.snapshot["projects"]["alpha"]["a"] -= 500
        self.refresh()
        self.assertEqual(self.ledger()["a"], 875)
        self.assertEqual(self.env.budget(self.alpha)["project_a"], 775)
        unchanged = self.env.ledger.read_bytes()
        self.assertFalse(account.install(self.env.root, self.snapshot)["updated"])
        self.assertEqual(unchanged, self.env.ledger.read_bytes())

    def test_cleanup_timeout_counts_only_against_tighter_account(self):
        with patch.object(self.env.cloud, "list_objects_v2", create=True, side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                shared.cleanup.sweep(
                    self.env.root, lambda: (self.env.cloud, "bucket"), self.env.now, daily=True
                )
        self.snapshot["margin"]["a"] += 100
        self.refresh()
        self.assertEqual(self.ledger()["a"], 899)
        self.assertEqual(self.env.budget(self.alpha)["project_a"], 900)

    def test_refresh_after_unacknowledged_write_preserves_charge_and_order(self):
        with (
            patch.object(shared.worker, "send", side_effect=TimeoutError),
            self.assertRaises(TimeoutError),
        ):
            self.env.submit(self.alpha)
        before = self.ledger()
        job = identity(self.alpha)
        path = self.env.root / (job + ".json")
        original = path.read_bytes()
        self.snapshot["projects"]["alpha"]["a"] -= 100
        self.snapshot["limit"]["a"] -= 300
        self.refresh()
        after = self.ledger()
        self.assertEqual(after["a"], before["a"] - 300)
        self.assertEqual(after["projects"]["alpha"]["a"], before["projects"]["alpha"]["a"] - 100)
        self.assertEqual(after["active"], job)
        self.assertEqual(self.env.budget(self.alpha)["reason"], "part-outcome-unknown")
        self.assertEqual(self.env.budget(self.beta)["reason"], "reservation-busy")
        self.assertEqual(path.read_bytes(), original)

    def test_legacy_account_uses_recorded_balance_as_a_lower_bound_on_spend(self):
        self.spend(self.alpha, 20, 12)
        row = self.ledger()
        row.pop("operation_basis", None)
        save(self.env.ledger, row)
        self.snapshot["limit"]["b"] -= 900
        self.snapshot["projects"]["alpha"]["b"] = 20
        self.refresh()
        self.assertEqual(self.ledger()["b"], 1088)
        self.assertEqual(self.env.budget(self.alpha)["project_b"], 8)

    def test_new_period_resets_only_after_fresh_approval(self):
        self.spend(self.alpha, 20, 12)
        self.snapshot["limit"]["a"] -= 999
        self.snapshot["projects"]["alpha"]["b"] = 10
        self.refresh()
        self.assertEqual(self.ledger()["a"], 0)
        self.assertEqual(self.env.budget(self.alpha)["project_b"], 0)
        self.env.now = self.snapshot["period_end"]
        self.assertEqual(self.env.budget(self.alpha)["reason"], "budget-expired")
        self.snapshot = deepcopy(self.env.snapshot)
        self.snapshot.update(
            period_start=self.env.now,
            period_end=self.env.now + 20000,
            valid_until=self.env.now + 8000,
        )
        self.refresh()
        self.assertEqual(self.env.budget(self.alpha)["project_b"], 1000)
        self.assertEqual(self.ledger()["a"], 1000)
        (period,) = self.ledger()["periods"]
        self.assertEqual(period["a"], 0)
        self.assertEqual(period["period_start"], self.env.snapshot["period_start"])
        self.assertEqual(period["period_end"], self.snapshot["period_start"])
        self.assertEqual(period["operation_usage"]["account"], dict(a=520, b=212))
        self.assertEqual(period["operation_usage"]["projects"]["alpha"], dict(a=20, b=12))
        self.assertEqual(self.env.submit(self.beta)["state"], "complete")

    def test_query_cannot_mix_pre_refresh_balances_and_post_refresh_admission(self):
        # Arrange the writer precisely after the first ledger read. Real
        # non-blocking flock calls arbitrate the two opens in this process.
        from pathlib import Path

        read = Path.read_bytes
        attempts = []
        self.snapshot["limit"]["a"] = 1001

        def racing_read(path):
            raw = read(path)
            if path == self.env.ledger and not attempts:
                attempts.append("started")
                try:
                    self.refresh()
                except BlockingIOError:
                    attempts.append("busy")
                else:
                    attempts.append("updated")
            return raw

        with patch.object(Path, "read_bytes", racing_read):
            result = self.env.budget(self.alpha)
        self.assertEqual(attempts, ["started", "busy"])
        self.assertEqual((result["reason"], result["a"]), ("ok", 1000))
        self.refresh()
        result = self.env.budget(self.alpha)
        self.assertEqual((result["reason"], result["a"]), ("operations-exhausted", 1))
        shared.cli.rpc.assert_not_called()

    def test_invalid_basis_does_not_authorize_storage_or_refresh(self):
        original = self.ledger()
        for invalid in (
            None,
            {},
            dict(account=dict(a=True, b=2200), projects=original["projects"]),
            dict(account=dict(a=1499, b=2200), projects=original["projects"]),
        ):
            with self.subTest(invalid=invalid):
                save(self.env.ledger, dict(original, operation_basis=invalid))
                before = self.env.ledger.read_bytes()
                self.assertEqual(
                    self.env.budget(self.alpha),
                    dict(allowed=False, reason="invalid-operation-basis"),
                )
                with self.assertRaisesRegex(PermissionError, "invalid-operation-basis"):
                    self.env.submit(self.alpha)
                with self.assertRaisesRegex(InputProblem, "invalid-operation-basis"):
                    self.refresh()
                self.assertEqual(before, self.env.ledger.read_bytes())
        shared.cli.rpc.assert_not_called()

    def test_old_writer_cannot_overwrite_new_limits(self):
        grant = shared.dyn.Budget(identity(self.alpha), claim=self.env.claim[self.alpha])
        self.snapshot["projects"]["alpha"]["a"] = 3
        self.refresh()
        approved = self.env.ledger.read_bytes()
        with self.assertRaisesRegex(InputProblem, "ledger-changed"):
            grant.spend(a=5, b=1)
        self.assertEqual(approved, self.env.ledger.read_bytes())

    def test_late_project_starts_with_its_own_limit_only(self):
        self.spend(self.alpha, 20, 12)
        self.snapshot["projects"]["gamma"] = shared.limits(20, 24, 32)
        self.refresh()
        row = self.ledger()
        self.assertEqual(row["projects"]["gamma"], self.snapshot["projects"]["gamma"])
        self.assertEqual(row["a"], 980)
        self.assertEqual(row["b"], 1988)
        self.assertEqual(row["projects"]["alpha"]["a"], 880)

    def test_missing_usage_in_persisted_snapshot_does_not_default_to_zero(self):
        row = self.ledger()
        del row["account"]["used"]["a"]
        save(self.env.ledger, row)
        original = self.env.ledger.read_bytes()
        self.assertEqual(
            self.env.budget(self.alpha), dict(allowed=False, reason="unknown-allowance")
        )
        with self.assertRaisesRegex(InputProblem, "unknown-allowance"):
            self.refresh()
        self.assertEqual(original, self.env.ledger.read_bytes())
        shared.cli.rpc.assert_not_called()

    def test_different_order_approval_never_exposes_foreign_failure(self):
        job = identity(self.alpha)
        save(
            self.env.root / (job + ".json"),
            dict(
                n=job,
                url=self.alpha,
                route="r2",
                approval=list(self.env.claim[self.beta]),
                failure=dict(category="source-denied", reason="source-access-denied"),
            ),
        )
        self.assertEqual(self.env.budget(self.alpha), dict(allowed=False, reason="not-reserved"))
        with self.assertRaisesRegex(PermissionError, "not-reserved"):
            self.env.submit(self.alpha)
        shared.cli.rpc.assert_not_called()

    def test_shared_window_remains_charged_when_project_exhausts_allowance(self):
        env = self.env
        env.interrupt = True
        with self.assertRaisesRegex(InputProblem, "short-source"):
            env.submit(self.alpha)
        before = self.ledger()
        self.snapshot["projects"]["alpha"]["a"] = 900 - before["projects"]["alpha"]["a"]
        self.refresh()
        env.now += 301
        env.interrupt = False
        self.assertEqual(env.budget(self.alpha)["reason"], "project-exhausted")
        self.assertEqual(env.budget(self.alpha)["project_a"], 0)
        self.assertEqual(before["retained"], self.ledger()["retained"])
        original = list(env.cloud.puts)
        with self.assertRaisesRegex(PermissionError, "project-exhausted"):
            env.submit(self.alpha)
        self.assertEqual(env.cloud.puts, original)
        self.assertEqual(env.submit(self.beta)["state"], "complete")
        self.assertEqual(before["retained"], self.ledger()["retained"])
        self.assertFalse(env.cloud.aborts)
