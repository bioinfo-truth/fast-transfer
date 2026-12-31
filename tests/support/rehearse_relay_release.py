"""Local-only rehearsal against the previous account-aware build. No service access."""

from contextlib import ExitStack
import fcntl
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

import test_ft_account as fixtures

REPO = Path(__file__).resolve().parents[2]
PREVIOUS = "bf611178f61601ee7644689d5d976f248e810b5d"
BUILDER = "scripts/build-relay-release.py"


def command(*argv, cwd=REPO):
    return subprocess.check_output(argv, cwd=cwd, text=True, stderr=subprocess.STDOUT).strip()


class Rehearsal(fixtures.RelayFixture):
    configure = fixtures.Account.configure
    register = fixtures.Account.register
    submit = fixtures.Account.submit

    @classmethod
    def setUpClass(cls):
        cls.builds = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.revision = command("git", "rev-parse", "HEAD")
        for name, rev in (("old", PREVIOUS), ("candidate", cls.revision)):
            checkout = cls.builds / (name + "-checkout")
            command(
                "git", "clone", "-q", "--local", "--no-hardlinks", "--no-checkout", REPO, checkout
            )
            command("git", "checkout", "-q", "--detach", rev, cwd=checkout)
            output = command(sys.executable, "-ISB", BUILDER, cls.builds / name, cwd=checkout)
            if json.loads(output)["revision"] != rev:
                raise RuntimeError("wrong-revision")
        cls.operator = cls.builds / "operator"
        command(
            sys.executable,
            "-ISB",
            BUILDER,
            "--operator-only",
            cls.operator,
            cwd=cls.builds / "candidate-checkout",
        )

    def setUp(self):
        super().setUp()
        self.home = self.root
        self.root = self.home / ".local/state/fast-transfer-url"
        self.root.mkdir(mode=0o700, parents=True)
        for sub in ("incoming", "deliveries"):
            (self.root / sub).mkdir()
        for mod, key in (
            (fixtures.cli, "A"),
            (fixtures.dyn, "B"),
            (fixtures.reserve, "B"),
            (fixtures.worker, "ROOT"),
        ):
            self.enterContext(patch.object(mod, key, self.root))
        self.ledger = self.root / "allowance.json"
        self.current = self.home / "current"
        self.current.symlink_to(self.builds / "old")
        self.register()
        self.job = fixtures.identity(self.first)
        self.guard_files = ["relay-dispatch.lock", "window.lock", self.job + ".lock"]
        for name in self.guard_files:
            (self.root / name).touch()
        (self.root / "approved-manifest").write_bytes(self.doc[self.first])

    def inventory(self):
        return {
            p.relative_to(self.root): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in self.root.rglob("*")
            if p.is_file()
        }

    def switch(self, name):
        # Only a fixture. No argument allows an existing site path or service.
        build = self.builds / name
        with ExitStack() as locks:
            for path in sorted(self.root.glob("*.lock")):
                fd = locks.enter_context(path.open("rb"))
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            row = json.loads(self.ledger.read_bytes())
            if row.get("active"):
                raise ValueError("active-window")
            if name == "old" and any("etag" in r for r in row["retained"].values()):
                raise ValueError("incompatible-receiver-state")
            command(
                sys.executable,
                "-ISB",
                BUILDER,
                "--verify",
                build,
                cwd=self.builds / (name + "-checkout"),
            )
            pending = self.home / "pending"
            pending.symlink_to(build)
            pending.replace(self.current)

    def cli(self, option, url, claim, code):
        # A frozen test clock keeps the synthetic billing period deterministic.
        script = self.current / "scripts/ft_url.py"
        driver = "import sys,runpy,time; now=float(sys.argv.pop(1)); time.time=lambda:now; sys.argv.pop(0); runpy.run_path(sys.argv[0],run_name='__main__')"
        run = subprocess.run(
            [
                sys.executable,
                "-ISB",
                "-c",
                driver,
                str(self.now),
                script,
                url,
                option,
                "--claim",
                *claim,
            ],
            cwd=self.home,
            env={"HOME": str(self.home), "FT_STORAGE_PIN": self.pin},
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(run.returncode, code, run.stdout + run.stderr)
        return json.loads(run.stdout)

    def check_paused(self):
        claim = self.claim[self.first]
        status = self.cli("--status", self.first, claim, 3)
        self.assertEqual(status["state"], "source-backoff")
        self.assertEqual(status["verified_bytes"], 0)
        self.assertEqual(self.cli("--budget", self.first, claim, 3)["reason"], "retry-pending")
        self.assertEqual(
            self.cli("--budget", self.first, self.claim[self.second], 3),
            dict(allowed=False, reason="not-reserved"),
        )

    def test_preserve_newest_state_across_switch_and_rollback(self):
        self.interrupt = True
        with self.assertRaisesRegex(fixtures.InputProblem, "short-source"):
            self.submit(self.first)
        checkpoint = self.inventory()
        self.check_paused()
        self.switch("candidate")
        self.check_paused()
        self.assertEqual(self.inventory(), checkpoint)
        self.assertEqual(self.submit(self.second)["state"], "complete")
        updated = self.inventory()
        self.assertNotEqual(updated[Path("allowance.json")], checkpoint[Path("allowance.json")])
        self.switch("old")
        self.check_paused()
        self.assertEqual(self.inventory(), updated)
        self.switch("candidate")
        self.interrupt = False
        self.now += 301
        self.assertEqual(self.submit(self.first)["state"], "complete")
        key = self.cloud.created[0]
        self.assertEqual([i for k, i in self.cloud.puts if k == key], [1, 2])

    def test_refuse_switch_under_lock_or_unresolved_active_window(self):
        for name in self.guard_files:
            with self.subTest(lock=name), (self.root / name).open("rb") as fd:
                fcntl.flock(fd, fcntl.LOCK_EX)
                with self.assertRaises(BlockingIOError):
                    self.switch("candidate")
        row = json.loads(self.ledger.read_bytes())
        self.ledger.write_text(json.dumps(dict(row, active=self.job)))
        with self.assertRaisesRegex(ValueError, "active-window"):
            self.switch("candidate")
        self.assertEqual(self.current.resolve(), self.builds / "old")

    def test_refuse_downgrade_with_parked_object(self):
        self.switch("candidate")
        write = fixtures.worker.write_chunk

        def fail(stream, data, directory, reason):
            if reason == "receiver-space":
                raise fixtures.InputProblem(reason)
            write(stream, data, directory, reason)

        with (
            patch.object(fixtures.worker, "write_chunk", side_effect=fail),
            self.assertRaisesRegex(fixtures.InputProblem, "receiver-space"),
        ):
            self.submit(self.second)
        before = self.inventory()
        with self.assertRaisesRegex(ValueError, "incompatible-receiver-state"):
            self.switch("old")
        self.assertEqual(self.current.resolve(), self.builds / "candidate")
        self.assertEqual(self.inventory(), before)

    def test_operator_is_separate_and_not_a_relay_release(self):
        self.switch("candidate")
        self.assertFalse((self.current / "scripts/ft_reconcile_empty.py").exists())
        self.assertFalse((self.current / "scripts/ft_lifecycle_audit.py").exists())
        command(
            sys.executable,
            "-ISB",
            BUILDER,
            "--verify",
            "--operator-only",
            self.operator,
            cwd=self.builds / "candidate-checkout",
        )
        module = json.loads((self.operator / "release.json").read_bytes())
        self.assertEqual(module["revision"], self.revision)
        self.assertEqual(set(module["files"]), {"scripts/ft_reconcile_empty.py", "scripts/ft_lifecycle_audit.py"})
        with self.assertRaises(subprocess.CalledProcessError):
            command(
                sys.executable,
                "-ISB",
                BUILDER,
                "--verify",
                self.operator,
                cwd=self.builds / "candidate-checkout",
            )

    def test_run_relay_suite_from_release_only(self):
        # Use a separate interpreter for the operator-only module. The regular
        # suite has no path to it, matching the timer's deployment.
        self.switch("candidate")
        suite = self.builds / "candidate-checkout/tests"
        driver = """
import sys, unittest
from pathlib import Path
payload = Path(sys.argv[1]).resolve()
operator = Path(sys.argv[2]).resolve()
audit = sys.argv[3] == "audit"
sys.path[:0] = [str(payload), sys.argv[4]]
if audit:
    sys.path.insert(0, str(operator / "scripts"))
tests = unittest.defaultTestLoader.loadTestsFromNames(sys.argv[5:])
result = unittest.TextTestRunner().run(tests)
for name, module in list(sys.modules.items()):
    if name.startswith(("ft_", "scripts.ft_", "fast_transfer.")):
        expected = operator if name in ("ft_reconcile_empty", "ft_lifecycle_audit") and audit else payload
        if not Path(module.__file__).resolve().is_relative_to(expected):
            raise SystemExit("unexpected-import")
if any((name in sys.modules) != audit for name in ("ft_reconcile_empty", "ft_lifecycle_audit")):
    raise SystemExit("operator-import")
if result.testsRun == 0 or result.skipped or not result.wasSuccessful():
    raise SystemExit("packaged-regression")
print(result.testsRun)
"""
        for mode in ("relay", "audit"):
            modules = sorted(
                p.stem
                for p in suite.glob("test_ft*.py")
                if p.stem.endswith("_audit") == (mode == "audit")
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-ISB",
                    "-c",
                    driver,
                    self.current,
                    self.operator,
                    mode,
                    suite,
                    *modules,
                ],
                capture_output=True,
                text=True,
                cwd=self.home,
                timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            print("packaged", mode, "tests", result.stdout.splitlines()[-1])

    def test_worker_layouts_without_controller_checkout(self):
        self.switch("candidate")
        for role in ("source", "receiver"):
            root = self.home / role
            tools = root / "tools"
            tools.mkdir(parents=True)
            shutil.copytree(self.current / "fast_transfer", root / "fast_transfer")
            for module in ("ft_window.py", "ft_public_worker.py"):
                shutil.copyfile(self.current / "scripts" / module, tools / module)
            env = {"HOME": str(self.home), "FT_DELIVERY_ROOT": str(root)}
            if role == "source":
                # Receiving commands must be denied by the source role.
                env["SSH_ORIGINAL_COMMAND"] = "window"
            else:
                for sub in ("incoming", "deliveries"):
                    (root / sub).mkdir(mode=0o700)
            result = subprocess.run(
                [sys.executable, "-ISB", tools / "ft_window.py"],
                cwd=root,
                env=env,
                input=json.dumps(dict(url=self.first, op="space", meta={"size": 5}, pos=0)),
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(
                result.returncode, 1 if role == "source" else 0, result.stdout + result.stderr
            )
            if role == "source":
                self.assertEqual(json.loads(result.stdout), {"error": "operation"})
            else:
                self.assertEqual(json.loads(result.stdout)["offset"], 0)

    def test_packaged_receiver_reopens_interrupted_window(self):
        self.switch("candidate")
        write = fixtures.worker.write_chunk

        def interrupt(stream, data, directory, reason):
            write(stream, data, directory, reason)
            if reason == "receiver-space":
                raise SystemExit(72)

        with (
            patch.object(fixtures.worker, "write_chunk", side_effect=interrupt),
            self.assertRaises(SystemExit),
        ):
            self.submit(self.first)
        state = json.loads((self.root / (self.job + ".json")).read_bytes())
        part = self.root / "incoming" / ("r2-" + self.job) / "data.part"
        self.assertEqual(part.stat().st_size, fixtures.dyn.Mi)
        request = dict(url=self.first, pos=0, meta=state["meta"])

        def call(op, *, source=False, **fields):
            env = {"HOME": str(self.home), "FT_DELIVERY_ROOT": str(self.root)}
            if source:
                env["SSH_ORIGINAL_COMMAND"] = "window"
            result = subprocess.run(
                [sys.executable, "-ISB", self.current / "scripts/ft_window.py"],
                cwd=self.root,
                env=env,
                input=json.dumps(dict(request, op=op, **fields)),
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, int(source), result.stdout + result.stderr)
            return json.loads(result.stdout)

        before = self.inventory()
        reply = call("space")
        self.assertEqual(reply["suffix"], fixtures.dyn.Mi)
        fields = dict(
            suffix=reply["suffix"], sha=state["window"]["sha"], length=state["window"]["length"]
        )
        self.assertEqual(call("recover-tail", source=True, **fields), {"error": "operation"})
        self.assertEqual(self.inventory(), before)
        self.assertEqual(call("recover-tail", **fields), {"offset": 0})
        self.assertEqual(part.stat().st_size, 0)
        self.assertNotIn("suffix", call("space"))
        self.assertEqual(self.submit(self.first)["state"], "complete")

    def test_old_receiver_cannot_confirm_new_proof_then_upgrade_reuses_file(self):
        # Send the same controller request to two isolated release processes.
        def request(role, q):
            if q["op"] != "finish":
                return self.rpc(role, q)
            self.assertEqual(role, "sink")
            self.assertEqual(len(q["windows_sha256"]), 64)
            result = subprocess.run(
                [sys.executable, "-ISB", self.current / "scripts/ft_window.py"],
                cwd=self.root,
                env={"HOME": str(self.home), "FT_DELIVERY_ROOT": str(self.root)},
                input=json.dumps(q),
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout)

        with patch.object(fixtures.cli, "rpc", side_effect=request):
            with self.assertRaisesRegex(fixtures.InputProblem, "window-proof-required"):
                self.submit(self.first)
            path = self.root / (self.job + ".json")
            row = json.loads(path.read_bytes())
            self.assertEqual(row["event"], "window-closed")
            self.assertNotIn("record", row)
            dst = self.root / "deliveries" / ("r2-" + self.job) / "a.gz"
            inode = dst.stat().st_ino
            before = self.ledger.read_bytes()
            self.switch("candidate")
            with patch.object(fixtures.worker, "endpoint") as network:
                receipt = self.submit(self.first)
                network.assert_not_called()
            self.assertEqual(receipt["state"], "complete")
            self.assertTrue(receipt["gzip_verified"])
            self.assertEqual(dst.stat().st_ino, inode)
            self.assertEqual(before, self.ledger.read_bytes())
            self.assertEqual(dst.read_bytes(), self.files[self.first])

    def test_direct_build_is_private_even_under_permissive_umask(self):
        for role, flags in (("relay", []), ("operator", ["--operator-only"])):
            destination = self.home / role
            command_line = [sys.executable, "-ISB", BUILDER, *flags]
            checkout = self.builds / "candidate-checkout"
            subprocess.run(
                [*command_line, destination],
                umask=0,
                cwd=checkout,
                check=True,
                capture_output=True,
                timeout=30,
            )
            for path in (destination, *destination.rglob("*")):
                mode = 0o700 if path.is_dir() else 0o600
                self.assertEqual(path.stat().st_mode & 0o777, mode, path.name)
            (destination / "release.json").chmod(0o644)
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                command(*command_line, "--verify", destination, cwd=checkout)
            self.assertIn("unexpected-release-permissions", failure.exception.output)

    def test_refuse_altered_payload(self):
        path = self.builds / "candidate/scripts/ft_window.py"
        original = path.read_bytes()
        try:
            path.write_bytes(original + b"\n")
            with self.assertRaises(subprocess.CalledProcessError) as error:
                self.switch("candidate")
            self.assertIn("release-mismatch", error.exception.output)
            self.assertEqual(self.current.resolve(), self.builds / "old")
        finally:
            path.write_bytes(original)
