"""Static Compose checks and local entrypoint execution. Never contact a Docker engine."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy/client"
IMAGE = DEPLOY / "image"
BASE = DEPLOY / "compose.yaml"
ONLINE = DEPLOY / "compose.download.yaml"


class Isolated(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name) / "private workspace"
        for folder in ("jobs", "input", "state", "tmp"):
            (self.work / folder).mkdir(mode=0o700, parents=True)
        self.env = {
            "PATH": os.defpath,
            "HOME": str(self.work / "state"),
            "XDG_STATE_HOME": str(self.work / "state"),
            "TMPDIR": str(self.work / "tmp"),
        }


class Compose(Isolated):
    def config(self, *files, missing=None, success=True):
        if not shutil.which("docker"):
            self.skipTest("Docker Compose CLI not installed")
        env = dict(
            self.env,
            FT_UID="1234",
            FT_GID="1235",
            FT_WORKSPACE=str(self.work),
            DOCKER_CONFIG=str(self.work / "tmp"),
            DOCKER_HOST="unix://" + str(self.work / "absent.sock"),
            COMPOSE_DISABLE_ENV_FILE="true",
            FAST_TRANSFER_TOKEN_FILE="PRIVATE",
            FT_CONTAINER_DOWNLOAD="1",  # Host values cannot opt the base service into networking.
        )
        if missing:
            env.pop(missing)
        flags = [arg for file in files for arg in ("-f", file)]
        proc = subprocess.run(
            ["docker", "compose", *flags, "config", "--format", "json"],
            env=env,
            cwd=self.work,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if (
            "not a docker command" in proc.stderr
            or "unknown command: docker compose" in proc.stderr
        ):
            self.skipTest("Docker Compose plugin not installed")
        if not success:
            self.assertNotEqual(proc.returncode, 0)
            return proc.stderr
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("PRIVATE", proc.stdout)
        model = json.loads(proc.stdout)
        self.assertEqual(list(model["services"]), ["ft"])
        return model["services"]["ft"]

    def test_offline_default_and_explicit_download_overlay(self):
        service = self.config(BASE)
        self.assertEqual(service["network_mode"], "none")
        self.assertEqual(service["environment"]["FT_CONTAINER_DOWNLOAD"], "0")
        self.assertEqual(service["environment"]["XDG_STATE_HOME"], "/state")
        self.assertEqual(service["working_dir"], "/jobs")
        self.assertEqual(Path(service["build"]["context"]), IMAGE)
        self.assertEqual(service["build"]["network"], "none")
        self.assertEqual(service["pull_policy"], "never")
        self.assertEqual(service["user"], "1234:1235")
        self.assertIs(service["init"], True)
        self.assertIs(service["read_only"], True)
        self.assertEqual(service["cap_drop"], ["ALL"])
        self.assertIn("no-new-privileges=true", service["security_opt"])
        self.assertEqual(service["restart"], "no")
        for key in ("command", "entrypoint", "privileged", "ports", "devices", "secrets"):
            self.assertFalse(service.get(key))
        volumes = service["volumes"]
        self.assertEqual(len(volumes), 3)
        self.assertEqual({v["target"] for v in volumes}, {"/jobs", "/input", "/state"})
        for vol in volumes:
            self.assertEqual(vol["type"], "bind")
            self.assertEqual(Path(vol["source"]), self.work / vol["target"].lstrip("/"))
            self.assertEqual(vol.get("read_only", False), vol["target"] == "/input")
            self.assertFalse(vol["bind"].get("create_host_path"))
        service["network_mode"] = "bridge"
        service["environment"]["FT_CONTAINER_DOWNLOAD"] = "1"
        self.assertEqual(self.config(BASE, ONLINE), service)

    def test_missing_parameters_and_overlay_without_base_fail(self):
        for variable in ("FT_UID", "FT_GID", "FT_WORKSPACE"):
            self.assertIn(variable, self.config(BASE, missing=variable, success=False))
        self.config(ONLINE, success=False)

    def test_image_context_and_default_command(self):
        self.assertEqual(
            (IMAGE / ".dockerignore").read_text().splitlines(),
            ["**", "!Dockerfile", "!entrypoint.py", "!fast-transfer", "fast-transfer/**"],
        )
        self.assertEqual(BASE.read_text().count("create_host_path: false"), 3)
        dockerfile = (IMAGE / "Dockerfile").read_text().splitlines()
        self.assertEqual(
            [line for line in dockerfile if line.startswith(("ADD ", "COPY ", "RUN "))],
            ["COPY --chmod=0444 fast-transfer entrypoint.py ./"],
        )
        start = dockerfile.index("WORKDIR /opt/ft")
        self.assertEqual(dockerfile[start + 1], "COPY --chmod=0444 fast-transfer entrypoint.py ./")
        self.assertEqual(dockerfile[start + 2], "WORKDIR /jobs")
        self.assertIn("USER 65532:65532", dockerfile)
        self.assertIn(
            'ENTRYPOINT ["/usr/local/bin/python3", "-ISB", "/opt/ft/entrypoint.py"]', dockerfile
        )
        self.assertIn('CMD ["local", "list", "--json"]', dockerfile)


class Entrypoint(Isolated):
    def setUp(self):
        super().setUp()
        self.entry = self.work / "entrypoint.py"
        shutil.copyfile(IMAGE / "entrypoint.py", self.entry)
        subprocess.run(
            [
                sys.executable,
                "-ISB",
                ROOT / "scripts/build-client.py",
                "--output",
                self.work / "fast-transfer",
            ],
            cwd=self.work,
            env=self.env,
            capture_output=True,
            timeout=10,
            check=True,
        )

    def invoke(self, *args, online=False, code=0, fixture=""):
        cmd = [sys.executable, "-ISB"]
        if fixture:
            # Only the test environment is adjusted. The CLI still runs in its own interpreter.
            cmd.extend(
                [
                    "-c",
                    "import sys,os,shutil,runpy;sys.argv=sys.argv[1:];"
                    + fixture
                    + ";runpy.run_path(sys.argv[0],run_name='__main__')",
                ]
            )
        result = subprocess.run(
            [*cmd, self.entry, *args, "--json"],
            cwd=self.work / "jobs",
            env=dict(self.env, FT_CONTAINER_DOWNLOAD="1" if online else "0"),
            input=b"",
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        self.assertEqual(result.stderr, b"")
        return json.loads(result.stdout)

    @unittest.skipIf(
        not os.geteuid() or not os.getegid(), "positive entrypoint checks need non-root IDs"
    )
    def test_short_demo_uses_jobs_mount_and_removes_the_practice_directory(self):
        row = self.invoke(
            "demo", "--local",
            fixture=(
                "import types;from pathlib import Path;"
                "shutil.disk_usage=lambda p:types.SimpleNamespace("
                "free=20*1024**3 if Path(p)==Path('/') or Path(p).is_relative_to(Path.cwd()) "
                "else 16*1024**2)"
            ),
        )
        self.assertEqual((row["state"], row["registered"], row["verified_bytes"]), ("complete", False, 11))
        self.assertEqual(list((self.work / "jobs").iterdir()), [])

    def test_root_user_or_group_rejected(self):
        for func in ("geteuid", "getegid"):
            row = self.invoke("--version", code=2, fixture=f"os.{func}=lambda:0")
            self.assertEqual(row["reason"], "container_non_root_required")

    @unittest.skipIf(
        not os.geteuid() or not os.getegid(), "positive entrypoint checks need non-root IDs"
    )
    def test_offline_gate_and_foreground_only(self):
        self.assertIn("version", self.invoke("--version"))
        self.assertEqual(self.invoke("local", "list")["jobs"], [])
        for args in (
            ("local", "run", "batch"),
            ("run", "batch"),
            ("--no-color", "retry", "batch"),
            ("local", "retry", "batch"),
            ("local", "resume", "batch"),
            ("get", "manifest.json", "-o", "batch"),
            ("plan", "SRR000000"),
            ("plan", "https://example.invalid/test.txt","--probe"),
            ("get", "https://example.invalid/test.txt","--probe","--submit-only","-o","job"),
            ("get", "SRR000000", "--metadata-only"),
        ):
            self.assertEqual(self.invoke(*args, code=2)["reason"], "container_download_disabled")
        for args in (
            ("local", "run", "batch", "--background"),
            ("run", "batch", "-b"),
            ("board",),
            ("local", "retry", "-b", "batch"),
            ("local", "resume", "batch", "-bb"),
            ("local", "tui"),
            ("get", "manifest.json", "-o", "batch", "-b"),
        ):
            self.assertEqual(
                self.invoke(*args, code=2, online=True)["reason"], "container_foreground_required"
            )
        self.assertEqual(
            self.invoke("status", "PRIVATE", online=True, code=2)["reason"],
            "container_command_unsupported",
        )
        result = subprocess.run(
            [sys.executable, "-ISB", self.entry, "mcp", "--allow-download", "--job", "0" * 64],
            cwd=self.work,
            env=dict(self.env, FT_CONTAINER_DOWNLOAD="1"),
            timeout=5,
            input=b"",
            capture_output=True,
            check=False,
        )
        self.assertEqual((result.returncode, result.stdout), (2, b""))

    @unittest.skipIf(
        not os.geteuid() or not os.getegid(), "positive entrypoint checks need non-root IDs"
    )
    def test_index_and_job_survive_separate_cli_processes(self):
        data = b"test"
        src = self.work / "input/manifest.json"
        entry = {
            "name": "test.bin",
            "url": "https://example.invalid/data",
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "source": {
                "access": "public",
                "version": "test",
                "record_url": "https://example.invalid/record",
                "checksum_url": "https://example.invalid/hash",
                "redistribution": {
                    "status": "reviewed",
                    "note": "Synthetic",
                    "basis_url": "https://example.invalid/terms",
                },
            },
        }
        src.write_text(json.dumps({"schema_version": 1, "files": [entry]}))
        self.assertEqual(self.invoke("plan", src)["status"], "ready")
        # Exercise normal submission without requiring a multi-GiB test filesystem.
        submitted = self.invoke(
            "local",
            "submit",
            src,
            "-o",
            "batch",
            fixture="import types;shutil.disk_usage=lambda _:types.SimpleNamespace(free=20*1024**3)",
        )
        handle = "@" + submitted["job_id"]
        self.assertEqual(self.invoke("local", "list")["jobs"][0]["job_id"], submitted["job_id"])
        self.assertEqual(self.invoke("local", "pause", handle)["state"], "paused")
        output = self.work / "jobs/batch/test.bin"
        output.write_bytes(data)
        output.chmod(0o600)
        # The only file already exists, so foreground execution just rehashes it.
        resumed = self.invoke("local", "resume", handle, online=True)
        self.assertEqual((resumed["state"], resumed["verified_bytes"]), ("complete", len(data)))
        self.assertEqual(self.invoke("local", "status", handle)["state"], "complete")
        self.assertEqual(self.invoke("local", "verify", "batch")["state"], "complete")
        self.assertEqual(output.read_bytes(), data)


if __name__ == "__main__":
    unittest.main()
