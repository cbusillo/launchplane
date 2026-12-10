from pathlib import Path
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from control_plane.filestore_permissions import (
    filestore_permission_shell,
    normalize_filestore_permissions,
)


class FilestorePermissionTests(unittest.TestCase):
    def test_generated_shell_normalizes_plain_filestore_through_outer_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            filestore = root / "filestore with 'quotes' and $variables"
            filestore.mkdir()
            attachment = filestore / "attachment"
            attachment.write_bytes(b"plain attachment")
            attachment.chmod(stat.S_IRUSR)
            mountinfo = root / "mountinfo with 'quotes'"
            mountinfo.write_text("1 0 0:1 / / rw - ext4 fixture rw\n")
            (root / "python3").symlink_to(sys.executable)
            owner = f"{os.getuid()}:{os.getgid()}"
            command = (
                '/bin/bash -c \'filestore_database_path="$1"; target_owner="$2"; '
                + filestore_permission_shell(mountinfo)
                + "' _ "
                + shlex.join([str(filestore), owner])
            )
            subprocess.run(
                ["/bin/bash", "-c", command],
                env={**os.environ, "PATH": str(root) + os.pathsep + os.environ["PATH"]},
                check=True,
                capture_output=True,
                text=True,
            )
            metadata = attachment.stat()
            self.assertEqual((metadata.st_uid, metadata.st_gid), (os.getuid(), os.getgid()))
            self.assertTrue(metadata.st_mode & stat.S_IWUSR)
            self.assertTrue(metadata.st_mode & stat.S_IWGRP)
            self.assertEqual(attachment.read_bytes(), b"plain attachment")

    def test_overlay_maintenance_does_not_change_shared_lower_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            filestore = root / "filestore"
            filestore.mkdir()
            attachment = filestore / "attachment"
            attachment.write_bytes(b"shared lower attachment")
            mountinfo = root / "mountinfo"
            mountinfo.write_text(f"1 0 0:1 / {filestore} rw - overlay overlay rw\n")
            before = attachment.stat()
            owner = f"{filestore.stat().st_uid}:{filestore.stat().st_gid}"
            with patch("os.chown") as chown, patch("os.chmod") as chmod:
                normalize_filestore_permissions(filestore, owner, mountinfo)
            chown.assert_not_called()
            chmod.assert_not_called()
            self.assertEqual(attachment.stat(), before)
            with self.assertRaises(RuntimeError):
                normalize_filestore_permissions(filestore, owner + "0", mountinfo)

    def test_plain_filestore_fixes_only_wrong_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            mountinfo = root / "mountinfo"
            mountinfo.write_text("1 0 0:1 / / rw - ext4 fixture rw\n")
            outside = root / "outside"
            outside.write_bytes(b"outside")
            outside.chmod(0o400)
            filestore = root / "filestore"
            correct_dir = filestore / "correct"
            wrong_dir = filestore / "wrong"
            correct_dir.mkdir(parents=True)
            wrong_dir.mkdir()
            modes = {
                filestore: 0o770,
                correct_dir: 0o2775,
                correct_dir / "attachment": 0o664,
                correct_dir / "program": 0o770,
                wrong_dir: 0o700,
                wrong_dir / "attachment": 0o400,
                wrong_dir / "program": 0o744,
            }
            for entry, mode in modes.items():
                if not entry.exists():
                    entry.write_bytes(entry.name.encode())
                entry.chmod(mode)
            (correct_dir / "link").symlink_to(outside)
            correct = [filestore, correct_dir, *correct_dir.iterdir()]
            before = {entry: entry.lstat().st_ctime_ns for entry in correct}
            time.sleep(0.05)
            owner = f"{os.getuid()}:{os.getgid()}"

            normalize_filestore_permissions(filestore, owner, mountinfo)

            self.assertEqual({entry: entry.lstat().st_ctime_ns for entry in correct}, before)
            self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o400)
            self.assertEqual(stat.S_IMODE(wrong_dir.stat().st_mode), 0o770)
            self.assertEqual(stat.S_IMODE((wrong_dir / "attachment").stat().st_mode), 0o660)
            self.assertEqual(stat.S_IMODE((wrong_dir / "program").stat().st_mode), 0o774)
            self.assertEqual((wrong_dir / "attachment").read_bytes(), b"attachment")

            with patch("os.chown") as chown:
                normalize_filestore_permissions(filestore, owner, mountinfo)
            chown.assert_not_called()
            other_owner = f"{os.getuid()}:{os.getgid() + 1}"
            with patch("os.chown") as chown:
                normalize_filestore_permissions(filestore, other_owner, mountinfo)
            entries = {str(filestore), *(str(entry) for entry in filestore.rglob("*"))}
            self.assertEqual({call.args[0] for call in chown.call_args_list}, entries)
            for call in chown.call_args_list:
                self.assertEqual(call.args[1:], (os.getuid(), os.getgid() + 1))
                self.assertEqual(call.kwargs, {"follow_symlinks": False})
