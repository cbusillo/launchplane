import base64
import errno
import hashlib
import io
import json
import os
import shutil
import subprocess
import signal
import sys
import time
import tarfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

from pydantic import ValidationError

from control_plane.contracts.odoo_online_backup import OdooProdBackupCaptureEvidence
from control_plane.dokploy.online_backup import (
    ONLINE_ODOO_BACKUP_PROGRAM,
    PINNED_FILESTORE_CHECK_PROGRAM,
)
from control_plane.dokploy.post_deploy import (
    _build_dokploy_odoo_backup_restore_filestore_stage_script,
    _build_dokploy_odoo_backup_verification_script,
)


class OnlineBackupTests(unittest.TestCase):
    def test_native_dump_child_retains_capture_lock_after_coordinator_death(self) -> None:
        from control_plane.dokploy.cutover_host import BACKUP_MANIFEST_PROGRAM

        marker = self.root / "dump-child.json"
        environment = {**self.environment, "CUTOVER_CAPTURE_CLAIM": "1"}
        harness = r"""
import json,subprocess,sys,tempfile
spec=json.loads(sys.argv[1]);tempfile.tempdir=spec['scratch']
from tests.test_odoo_online_backup import OnlineBackupTests
fixture=OnlineBackupTests();fixture.setUp();fixture.environment.update(spec['environment'])
real_run=subprocess.run
def dump(command,**kwargs):
    if command[0]=='pg_dump':
        code="import json,os,sys,time;from pathlib import Path;Path(sys.argv[1]).write_text(json.dumps({'pid':os.getpid()}));time.sleep(60)"
        return real_run([sys.executable,'-c',code,spec['marker']],**kwargs)
    return fixture.dump(command,**kwargs)
fixture.capture(dump)
"""
        coordinator = subprocess.Popen(
            [
                sys.executable,
                "-c",
                harness,
                json.dumps(
                    {"scratch": str(self.root), "environment": environment, "marker": str(marker)}
                ),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(lambda: coordinator.kill() if coordinator.poll() is None else None)
        deadline = time.monotonic() + 10
        while not marker.exists() and coordinator.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(
            marker.exists(),
            coordinator.stderr.read()
            if coordinator.poll() is not None and coordinator.stderr
            else "dump child did not start",
        )
        child = json.loads(marker.read_text())["pid"]

        def kill_child() -> None:
            try:
                os.kill(child, signal.SIGKILL)
            except ProcessLookupError:
                pass

        self.addCleanup(kill_child)

        def observe() -> dict[str, object]:
            result = subprocess.run(
                [sys.executable, "-c", BACKUP_MANIFEST_PROGRAM],
                input=json.dumps({"directory": str(self.destination)}),
                capture_output=True,
                text=True,
                check=True,
                timeout=5,
            )
            return cast(dict[str, object], json.loads(result.stdout))

        self.assertEqual(observe()["state"], "uncertain")
        coordinator.kill()
        coordinator.communicate(timeout=5)
        self.assertEqual(observe()["state"], "uncertain")
        kill_child()
        deadline = time.monotonic() + 5
        result = observe()
        while result["state"] != "failed" and time.monotonic() < deadline:
            time.sleep(0.05)
            result = observe()
        self.assertEqual(result["state"], "failed")
        self.assertEqual(
            result["claim"],
            {"record_id": environment["BACKUP_RECORD_ID"], "nonce": environment["BACKUP_NONCE"]},
        )

    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.filestore = self.root / "filestore" / "example"
        self.filestore.mkdir(parents=True)
        self.destination = self.root / "backup"
        self.destination.mkdir()
        self.content = b"committed attachment before the cut"
        self.checksum = hashlib.sha1(self.content).hexdigest()
        self.fname = self.checksum[:2] + "/" + self.checksum
        self.source = self.filestore / self.fname
        self.source.parent.mkdir()
        self.source.write_bytes(self.content)
        self.fence = MagicMock()
        self.snapshot = MagicMock()
        self.fence.__enter__.return_value = self.fence
        self.snapshot.__enter__.return_value = self.snapshot
        self.reader = self.snapshot.cursor.return_value.__enter__.return_value
        from datetime import datetime, timezone

        self.reader.fetchone.return_value = ("00000001-00000001-1", datetime.now(timezone.utc))
        self.reader.__iter__.side_effect = lambda: iter(
            [(self.fname, self.checksum, len(self.content))]
        )
        self.psycopg = SimpleNamespace(connect=MagicMock(side_effect=[self.fence, self.snapshot]))
        self.environment = {
            "DATABASE_NAME": "example",
            "FILESTORE_ROOT": str(self.filestore.parent),
            "BACKUP_DIR": str(self.destination),
            "BACKUP_RECORD_ID": "backup-example",
            "BACKUP_NONCE": "c" * 64,
            "IMAGE_ID": "sha256:" + "d" * 64,
            "RESULT_MARKER": "RESULT",
        }
        self.output = io.StringIO()

    def dump(self, command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[0] == "pg_dump":
            self.fence.commit.assert_called_once()
            self.assertEqual(command[command.index("--snapshot") + 1], self.reader.fetchone()[0])
            Path(command[command.index("--file") + 1]).write_bytes(b"snapshot database dump")
        return subprocess.CompletedProcess(command, 0, stdout="1; TABLE ir_attachment\n")

    def capture(self, dump: object = None) -> dict[str, object]:
        with (
            patch.dict("sys.modules", {"psycopg2": self.psycopg}),
            patch.dict(os.environ, self.environment),
            patch("subprocess.run", side_effect=dump or self.dump),
            redirect_stdout(self.output),
        ):
            exec(ONLINE_ODOO_BACKUP_PROGRAM, {})
        payload = json.loads(base64.b64decode(self.output.getvalue().split("=", 1)[1]))
        OdooProdBackupCaptureEvidence.model_validate(payload)
        return cast(dict[str, object], payload)

    @property
    def pins(self) -> Path:
        return self.destination / "example-filestore"

    def make_legacy_archive_backup(self) -> Path:
        """Rewrite a fresh capture as the schema-2 archive backup taken before pins were kept."""
        archive_path = self.destination / "example-filestore.tar.gz"
        with tarfile.open(archive_path, "w:gz") as archive:
            archive.add(self.pins / "example", arcname="example")
        shutil.rmtree(self.pins)
        inventory_path = self.destination / "attachments.json"
        references = json.loads(inventory_path.read_text())
        for reference in references.values():
            del reference["sha256"]
        inventory_path.write_text(json.dumps(references, sort_keys=True))
        manifest_path = self.destination / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest.update(
            schema_version=2,
            filestore_archive_path=str(archive_path),
            filestore_archive_sha256=hashlib.sha256(archive_path.read_bytes()).hexdigest(),
            filestore_archive_size=archive_path.stat().st_size,
            attachment_inventory_sha256=hashlib.sha256(inventory_path.read_bytes()).hexdigest(),
        )
        manifest_path.write_text(json.dumps(manifest))
        return archive_path

    def stage(self, artifact: Path, verified: dict[str, object]) -> Path:
        digest = cast(str, verified["filestore_archive_sha256"])
        members = cast(int, verified["filestore_member_count"])
        unpacked = cast(int, verified["filestore_unpacked_size"])
        live = self.root / "live" / "example"
        live.mkdir(parents=True, exist_ok=True)
        staging = live.parent / ".restore"
        script = _build_dokploy_odoo_backup_restore_filestore_stage_script(
            compose_app_name="example",
            operation_id="restore-1",
            database_name="example",
            filestore_path=str(live.parent),
            filestore_archive_path=str(artifact),
            filestore_archive_sha256=digest,
            filestore_member_count=members,
            filestore_unpacked_size=unpacked,
            filestore_staging_path=str(staging),
            filestore_quarantine_path=str(live.parent / "quarantine"),
            data_volume="data",
            log_volume="logs",
        )
        program = script.split("python3 - <<'PY'\n", 1)[1].split("\nPY", 1)[0]
        environment = {
            "DATABASE_NAME": "example",
            "FILESTORE_PATH": str(live.parent),
            "FILESTORE_ARCHIVE_PATH": str(artifact),
            "EXPECTED_FILESTORE_ARCHIVE_SHA256": digest,
            "EXPECTED_FILESTORE_MEMBER_COUNT": str(members),
            "EXPECTED_FILESTORE_UNPACKED_SIZE": str(unpacked),
            "FILESTORE_STAGING_PATH": str(staging),
            "FILESTORE_QUARANTINE_PATH": str(live.parent / "quarantine"),
        }
        with patch.dict(os.environ, environment):
            try:
                exec(program, {})
            except SystemExit as ended:
                if ended.code:
                    raise
        return staging

    def verify(
        self, expected: dict[str, str] | None = None, artifact: Path | None = None
    ) -> dict[str, object]:
        artifact = artifact or self.pins
        script = _build_dokploy_odoo_backup_verification_script(
            compose_app_name="example",
            verification_nonce="e" * 64,
            backup_record_id="backup-example",
            database_name="example",
            filestore_path=str(self.filestore.parent),
            backup_dir=str(self.destination),
            database_dump_path=str(self.destination / "example.dump"),
            filestore_archive_path=str(artifact),
            manifest_path=str(self.destination / "manifest.json"),
        )
        program = script.split("python3 - <<'PY'\n", 1)[1].split("\nPY", 1)[0]
        output = io.StringIO()
        with (
            patch.dict(
                os.environ,
                {
                    "VERIFICATION_NONCE": "e" * 64,
                    "BACKUP_RECORD_ID": "backup-example",
                    "DATABASE_NAME": "example",
                    "FILESTORE_ROOT": str(self.filestore.parent),
                    "BACKUP_DIR": str(self.destination),
                    "DATABASE_DUMP_PATH": str(self.destination / "example.dump"),
                    "FILESTORE_ARCHIVE_PATH": str(artifact),
                    "MANIFEST_PATH": str(self.destination / "manifest.json"),
                    "RESULT_MARKER": "VERIFY",
                    "CAPTURE_EVIDENCE": json.dumps(expected or {}),
                },
            ),
            patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, stdout="1; TABLE\n"),
            ),
            redirect_stdout(output),
        ):
            exec(program, {})
        return cast(
            dict[str, object], json.loads(base64.b64decode(output.getvalue().split("=", 1)[1]))
        )

    def test_gc_after_cut_cannot_remove_pinned_attachment(self) -> None:
        # GC runs as soon as the attachment fence commits; the exported snapshot
        # and pinned files still contain the pre-delete reference.
        self.fence.commit.side_effect = self.source.unlink
        evidence = self.capture()
        self.assertFalse(self.source.exists())
        self.assertEqual((self.pins / "example" / self.fname).read_bytes(), self.content)
        self.assertEqual(evidence["attachment_file_count"], 1)
        self.assertFalse(list(self.destination.glob(".filestore-snapshot-*")))
        self.assertEqual(self.verify()["verification_status"], "pass")

    def test_backup_keeps_the_live_attachment_inode_instead_of_copying_its_bytes(self) -> None:
        evidence = self.capture()
        pinned = self.pins / "example" / self.fname
        self.assertTrue(os.path.samefile(pinned, self.source))
        self.assertEqual(
            sorted(path.name for path in self.destination.iterdir()),
            [
                "attachments.json",
                "example-filestore",
                "example.dump",
                "manifest.json",
            ],
        )
        self.assertEqual(
            evidence["filestore_archive_sha256"], evidence["attachment_inventory_sha256"]
        )
        verified = self.verify({"schema_version": "3"})
        self.assertEqual(evidence["schema_version"], 3)
        self.assertEqual(verified["verification_status"], "pass")
        self.assertEqual(verified["filestore_unpacked_size"], len(self.content))

    def test_restore_stages_a_separate_verified_copy_from_the_pins(self) -> None:
        self.capture()
        staging = self.stage(self.pins, self.verify())
        restored = staging / "example" / self.fname
        self.assertEqual(restored.read_bytes(), self.content)
        self.assertFalse(os.path.samefile(restored, self.source))

    def test_restore_refuses_a_pin_that_changed_after_verification(self) -> None:
        self.capture()
        verified = self.verify()
        pinned = self.pins / "example" / self.fname
        pinned.unlink()
        pinned.write_bytes(b"x" * len(self.content))
        with self.assertRaises(ValueError):
            self.stage(self.pins, verified)
        self.assertFalse((self.root / "live" / ".restore").exists())

    def test_backup_taken_before_pins_were_kept_still_verifies_and_restores(self) -> None:
        self.capture()
        archive_path = self.make_legacy_archive_backup()
        verified = self.verify({"schema_version": "2"}, artifact=archive_path)
        self.assertEqual(verified["verification_status"], "pass")
        staging = self.stage(archive_path, verified)
        self.assertEqual((staging / "example" / self.fname).read_bytes(), self.content)

    def test_cutover_pin_check_names_only_an_intact_pinned_filestore(self) -> None:
        evidence = self.capture()

        def check() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-c", PINNED_FILESTORE_CHECK_PROGRAM, str(self.pins), "example"],
                capture_output=True,
                text=True,
            )

        self.assertEqual(check().stdout.strip(), evidence["filestore_archive_sha256"])
        pinned = self.pins / "example" / self.fname
        pinned.unlink()
        pinned.write_bytes(b"x" * len(self.content))
        self.assertNotEqual(check().returncode, 0)

    def test_failed_final_sync_never_leaves_a_manifest_without_its_pins(self) -> None:
        real_fsync = os.fsync
        manifest = self.destination / "manifest.json"

        def fsync(descriptor: int) -> None:
            if manifest.exists():
                raise OSError("sync failed")
            real_fsync(descriptor)

        with patch("os.fsync", side_effect=fsync):
            try:
                self.capture()
            except OSError:
                pass
        self.assertEqual(manifest.exists(), self.pins.exists())

    def test_missing_corrupt_or_unreferenced_pin_fails_verification(self) -> None:
        self.capture()
        pinned = self.pins / "example" / self.fname
        for change in ("missing", "corrupt", "unreferenced"):
            with self.subTest(change):
                self.capture_fresh()
                if change == "unreferenced":
                    pinned.with_name("f" * 40).write_bytes(b"stray")
                else:
                    pinned.unlink()
                if change == "corrupt":
                    pinned.write_bytes(b"x" * len(self.content))
                result = self.verify()
                self.assertEqual(result["verification_status"], "fail")
                self.assertEqual(result["tar_status"], "fail")

    def capture_fresh(self) -> None:
        shutil.rmtree(self.destination)
        self.destination.mkdir()
        if not self.source.exists():
            self.source.write_bytes(self.content)
        self.psycopg.connect.side_effect = [self.fence, self.snapshot]
        self.fence.commit.reset_mock()
        self.output = io.StringIO()
        self.capture()

    def test_failed_dump_never_publishes_success(self) -> None:
        def fail(command: list[str], **_kwargs: object) -> None:
            self.dump(command)
            raise subprocess.CalledProcessError(23, command)

        with self.assertRaises(subprocess.CalledProcessError):
            self.capture(fail)
        self.assertFalse((self.destination / "manifest.json").exists())
        self.assertEqual(self.output.getvalue(), "")
        self.assertFalse(list(self.destination.glob(".filestore-snapshot-*")))

    def test_capture_claim_blocks_a_second_dispatch_even_before_any_dump_bytes(self) -> None:
        self.environment["CUTOVER_CAPTURE_CLAIM"] = "1"
        self.psycopg.connect.side_effect = RuntimeError("database unavailable")
        with self.assertRaisesRegex(RuntimeError, "database unavailable"):
            self.capture()
        claim = self.destination.with_name(self.destination.name + ".attempt.json")
        self.assertEqual(
            json.loads(claim.read_text()),
            {
                "record_id": self.environment["BACKUP_RECORD_ID"],
                "nonce": self.environment["BACKUP_NONCE"],
                "lock_inherited": True,
            },
        )
        self.assertFalse(tuple(self.destination.iterdir()))
        self.psycopg.connect.reset_mock()
        with self.assertRaises(FileExistsError):
            self.capture()
        self.psycopg.connect.assert_not_called()

    def test_manifest_preserves_the_capture_nonce(self) -> None:
        self.capture()
        manifest = json.loads((self.destination / "manifest.json").read_text())
        self.assertEqual(manifest["backup_nonce"], self.environment["BACKUP_NONCE"])

    def test_missing_or_corrupt_committed_attachment_blocks_capture(self) -> None:
        self.source.write_bytes(b"wrong bytes")
        with self.assertRaisesRegex(RuntimeError, "integrity"):
            self.capture()
        self.assertFalse((self.destination / "manifest.json").exists())

    def test_attachment_damaged_during_the_dump_never_publishes_success(self) -> None:
        def damage(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[0] == "pg_dump":
                with self.source.open("r+b") as handle:
                    handle.write(b"x" * len(self.content))
            return self.dump(command, **kwargs)

        with self.assertRaisesRegex(RuntimeError, "integrity"):
            self.capture(damage)
        self.assertFalse((self.destination / "manifest.json").exists())
        self.assertFalse(self.pins.exists())

    def test_every_pin_is_synced_before_the_backup_is_published(self) -> None:
        synced: set[int] = set()
        real_fsync = os.fsync

        def fsync(descriptor: int) -> None:
            synced.add(os.fstat(descriptor).st_ino)
            real_fsync(descriptor)

        with patch("os.fsync", side_effect=fsync):
            self.capture()
        self.assertIn(self.source.stat().st_ino, synced)

    def test_missing_attachment_blocks_before_dump(self) -> None:
        self.source.unlink()
        with self.assertRaises(FileNotFoundError):
            self.capture()
        self.fence.commit.assert_not_called()
        self.assertFalse((self.destination / "manifest.json").exists())

    def test_cross_filesystem_pinning_fails_without_incoherent_copy_fallback(self) -> None:
        with patch("os.link", side_effect=OSError(errno.EXDEV, "cross-device link")):
            with self.assertRaises(OSError):
                self.capture()
        self.fence.commit.assert_not_called()
        self.assertFalse((self.destination / "manifest.json").exists())

    def test_unpublished_pins_never_publish_success(self) -> None:
        with patch("pathlib.Path.rename", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.capture()
        self.assertFalse((self.destination / "manifest.json").exists())
        self.assertEqual(self.output.getvalue(), "")
        self.assertFalse(list(self.destination.glob(".filestore-snapshot-*")))

    def test_matching_legacy_archive_hash_does_not_hide_missing_referenced_file(self) -> None:
        self.capture()
        archive_path = self.make_legacy_archive_backup()
        with tarfile.open(archive_path, "w:gz") as archive:
            archive.add(self.filestore, arcname="example", recursive=False)
        manifest_path = self.destination / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["filestore_archive_sha256"] = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        manifest["filestore_archive_size"] = archive_path.stat().st_size
        manifest_path.write_text(json.dumps(manifest))
        result = self.verify(artifact=archive_path)
        self.assertEqual(result["verification_status"], "fail")
        self.assertEqual(result["tar_status"], "fail")

    def test_capture_binding_rejects_manifest_downgrade(self) -> None:
        evidence = OdooProdBackupCaptureEvidence.model_validate(self.capture())
        manifest_path = self.destination / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["schema_version"] = 1
        manifest_path.write_text(json.dumps(manifest))
        result = self.verify({"schema_version": str(evidence.schema_version)})
        self.assertEqual(result["verification_status"], "fail")
        self.assertEqual(result["manifest_status"], "fail")

    def test_capture_contract_rejects_missing_snapshot_or_image(self) -> None:
        evidence = self.capture()
        for field in ("postgres_snapshot_id", "image_id", "recovery_point_at"):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                OdooProdBackupCaptureEvidence.model_validate(
                    {k: v for k, v in evidence.items() if k != field}
                )

    def test_rejected_duplicate_cannot_mark_a_live_native_capture_as_failed(self) -> None:
        self.environment["CUTOVER_CAPTURE_CLAIM"] = "1"
        claim = self.destination.with_name(self.destination.name + ".attempt.json")
        claim.write_text(
            json.dumps(
                {
                    "record_id": self.environment["BACKUP_RECORD_ID"],
                    "nonce": self.environment["BACKUP_NONCE"],
                }
            )
        )
        with self.assertRaises(FileExistsError):
            self.capture()
        self.psycopg.connect.assert_not_called()
        self.assertFalse(
            self.destination.with_name(self.destination.name + ".failed.json").exists()
        )
