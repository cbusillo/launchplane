"""Registry-free program shipped to the Odoo script runner for online backups."""

ONLINE_ODOO_BACKUP_PROGRAM = r"""
import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

import psycopg2


def digest_file(path, *algorithms):
    digests = [hashlib.new(algorithm) for algorithm in algorithms or ("sha256",)]
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            for digest in digests:
                digest.update(chunk)
    values = [digest.hexdigest() for digest in digests]
    return values[0] if len(values) == 1 else values


def sync_file(path):
    with path.open("rb") as handle:
        os.fsync(handle.fileno())


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


capture_claim_owned=False
capture_lock=None

def capture():
    global capture_claim_owned,capture_lock
    database_name = os.environ["DATABASE_NAME"]
    backup_dir = Path(os.environ["BACKUP_DIR"])
    root = Path(os.environ["FILESTORE_ROOT"])
    if root.name != database_name:
        root = root / database_name
    if root.is_symlink() or not root.is_dir() or root.resolve() != root.absolute():
        raise RuntimeError("Filestore must be an existing directory without symlinks")
    if backup_dir.resolve() != backup_dir.absolute() or any(backup_dir.iterdir()):
        raise RuntimeError("Backup destination must be a new empty directory without symlinks")
    if os.environ.get('CUTOVER_CAPTURE_CLAIM') == '1':
        claim=backup_dir.with_name(backup_dir.name+'.attempt.json')
        capture_lock=os.open(backup_dir.with_name(backup_dir.name+'.capture.lock'),os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
        fcntl.flock(capture_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        descriptor,temporary=tempfile.mkstemp(dir=claim.parent,prefix='.capture-claim-')
        try:
            with os.fdopen(descriptor,'w') as handle:
                os.fchmod(handle.fileno(),0o600)
                json.dump({'record_id':os.environ['BACKUP_RECORD_ID'],'nonce':os.environ['BACKUP_NONCE'],'lock_inherited':True},handle)
                handle.flush();os.fsync(handle.fileno())
            os.link(temporary,claim)
        finally: os.unlink(temporary)
        descriptor=os.open(claim.parent,os.O_RDONLY|os.O_DIRECTORY)
        try: os.fsync(descriptor)
        finally: os.close(descriptor)
        capture_claim_owned=True
    image_id = os.environ["IMAGE_ID"]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise RuntimeError("Backup requires an immutable running image identity")

    connection_values = dict(
        dbname=database_name,
        host=os.environ.get("ODOO_DB_HOST", "database"),
        port=os.environ.get("ODOO_DB_PORT", "5432"),
        user=os.environ.get("ODOO_DB_USER", "odoo"),
        password=os.environ.get("ODOO_DB_PASSWORD", ""),
        connect_timeout=10,
        application_name="launchplane-online-backup",
    )
    dump_path = backup_dir / (database_name + ".dump")
    # The verified pins are the filestore artifact: same filesystem, no copied bytes.
    artifact_path = backup_dir / (database_name + "-filestore")
    inventory_path = backup_dir / "attachments.json"
    manifest_path = backup_dir / "manifest.json"
    pin_parent = Path(tempfile.mkdtemp(prefix=".filestore-snapshot-", dir=backup_dir))
    pin_root = pin_parent / database_name
    pin_root.mkdir()
    references = {}
    attachment_count = 0
    published = False
    try:
        # A separate lock transaction lets attachment writers and Odoo's SHARE-mode
        # GC resume while the exported snapshot remains alive for pg_dump.
        with psycopg2.connect(**connection_values) as fence:
            with fence.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '10s'")
                cursor.execute("SET LOCAL statement_timeout = '30s'")
                cursor.execute("LOCK TABLE ir_attachment IN SHARE ROW EXCLUSIVE MODE")
                with psycopg2.connect(**connection_values) as snapshot:
                    snapshot.set_session(isolation_level="REPEATABLE READ", readonly=True)
                    with snapshot.cursor() as reader:
                        reader.execute("SELECT pg_export_snapshot(), clock_timestamp()")
                        snapshot_id, recovery_point = reader.fetchone()
                        reader.execute(
                            "SELECT store_fname, checksum, file_size FROM ir_attachment "
                            "WHERE store_fname IS NOT NULL ORDER BY store_fname"
                        )
                        for fname, checksum, file_size in reader:
                            attachment_count += 1
                            if (
                                not isinstance(checksum, str)
                                or not re.fullmatch(r"[0-9a-f]{40}", checksum)
                                or fname != checksum[:2] + "/" + checksum
                                or not isinstance(file_size, int)
                                or file_size < 0
                            ):
                                raise RuntimeError("Unsupported attachment storage reference")
                            reference = dict(checksum=checksum, file_size=file_size)
                            if fname in references:
                                if references[fname] != reference:
                                    raise RuntimeError("Conflicting attachment references")
                                continue
                            source = root / fname
                            if source.parent.is_symlink() or not stat.S_ISREG(source.lstat().st_mode):
                                raise RuntimeError("Attachment must be a regular local file")
                            destination = pin_root / fname
                            destination.parent.mkdir(exist_ok=True)
                            # Content-addressed Odoo files are immutable. Hard links retain
                            # them through delete/GC without copying bytes under the fence.
                            os.link(source, destination, follow_symlinks=False)
                            references[fname] = reference
                    fence.commit()
                    dump_environment = dict(os.environ, PGPASSWORD=connection_values["password"])
                    subprocess.run(
                        [
                            "pg_dump", "--host", connection_values["host"],
                            "--port", connection_values["port"],
                            "--username", connection_values["user"],
                            "--format", "custom", "--snapshot", snapshot_id,
                            "--lock-wait-timeout=10s", "--file", str(dump_path), database_name,
                        ],
                        env=dump_environment, check=True, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        pass_fds=(capture_lock,) if capture_lock is not None else (),
                    )
        if dump_path.stat().st_size == 0:
            raise RuntimeError("Empty database dump")
        subprocess.run(
            ["pg_restore", "--list", str(dump_path)], check=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=(capture_lock,) if capture_lock is not None else (),
        )
        subprocess.run(
            ["pg_restore", "--no-owner", "--no-acl", "--file=/dev/null", str(dump_path)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=(capture_lock,) if capture_lock is not None else (),
        )
        # The pins are the artifact: read each once after the dump, record its
        # SHA-256, and make its bytes durable before anything is published.
        for fname, reference in references.items():
            pinned = pin_root / fname
            sha1, sha256 = digest_file(pinned, "sha1", "sha256")
            if pinned.stat().st_size != reference["file_size"] or sha1 != reference["checksum"]:
                raise RuntimeError("Attachment integrity failed")
            sync_file(pinned)
            reference["sha256"] = sha256
        inventory_path.write_text(json.dumps(references, sort_keys=True), encoding="utf-8")
        for folder in (*{(pin_root / fname).parent for fname in references}, pin_root, pin_parent):
            sync_directory(folder)
        pin_parent.rename(artifact_path)
        pin_parent = artifact_path
        sync_directory(backup_dir)
        inventory_sha256 = digest_file(inventory_path)
        evidence = dict(
            schema_version=3,
            backup_record_id=os.environ["BACKUP_RECORD_ID"],
            database_name=database_name,
            database_dump_sha256=digest_file(dump_path),
            filestore_archive_sha256=inventory_sha256,
            database_dump_size=dump_path.stat().st_size,
            filestore_archive_size=inventory_path.stat().st_size,
            consistency_protocol="postgres-exported-snapshot-odoo-hardlinks-v1",
            postgres_snapshot_id=snapshot_id,
            recovery_point_at=recovery_point.isoformat(),
            image_id=image_id,
            attachment_count=attachment_count,
            attachment_file_count=len(references),
            attachment_inventory_sha256=inventory_sha256,
        )
        manifest = dict(
            evidence, backup_dir=str(backup_dir), database_dump_path=str(dump_path),
            filestore_archive_path=str(artifact_path), manifest_path=str(manifest_path),
            captured_at=recovery_point.isoformat(),
            backup_nonce=os.environ['BACKUP_NONCE'],
        )
        for artifact in (dump_path, inventory_path):
            sync_file(artifact)
        temporary_manifest = backup_dir / ".manifest.json"
        temporary_manifest.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
        sync_file(temporary_manifest)
        os.replace(temporary_manifest, manifest_path)
        # The manifest is the commit point: from here the pins stay with it.
        published = True
        result = dict(evidence, backup_nonce=os.environ["BACKUP_NONCE"])
        encoded = base64.b64encode(json.dumps(result, sort_keys=True).encode()).decode("ascii")
        print(os.environ["RESULT_MARKER"] + "=" + encoded, flush=True)
    finally:
        if not published:
            shutil.rmtree(pin_parent)


try:
    capture()
except Exception:
    if capture_claim_owned:
        directory=Path(os.environ['BACKUP_DIR'])
        claim=directory.with_name(directory.name+'.attempt.json')
        expected={'record_id':os.environ['BACKUP_RECORD_ID'],'nonce':os.environ['BACKUP_NONCE'],'lock_inherited':True}
        if claim.is_file() and not claim.is_symlink() and json.loads(claim.read_text())==expected:
            failure=directory.with_name(directory.name+'.failed.json')
            descriptor=os.open(failure,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(descriptor,'w') as handle:
                json.dump(expected,handle);handle.flush();os.fsync(handle.fileno())
            descriptor=os.open(failure.parent,os.O_RDONLY|os.O_DIRECTORY)
            try: os.fsync(descriptor)
            finally: os.close(descriptor)
    raise
finally:
    if capture_lock is not None: os.close(capture_lock)
"""


# Shared by verification, restore staging and the cutover restore probe.
# A check fails with ValueError.
PINNED_FILESTORE_PROGRAM = r"""
def read_pinned_filestore(artifact, database_name, references, copy_to=None, owner=None):
    import hashlib, os, re, stat

    def opened(path, flags):
        return os.open(path, flags | os.O_NOFOLLOW)

    top = artifact / database_name
    if artifact.is_symlink() or not artifact.is_dir() or os.listdir(artifact) != [database_name]:
        raise ValueError("pinned filestore layout")
    if top.is_symlink() or not top.is_dir():
        raise ValueError("pinned filestore layout")
    members, unpacked, seen = 1, 0, set()
    folders = [(top, copy_to / database_name if copy_to else None)]
    for prefix in sorted(os.listdir(top)):
        folder = top / prefix
        if not re.fullmatch("[0-9a-f]{2}", prefix) or folder.is_symlink() or not folder.is_dir():
            raise ValueError("pinned filestore layout")
        folders.append((folder, copy_to / database_name / prefix if copy_to else None))
    for folder, destination in folders:
        if destination is not None:
            destination.mkdir(mode=0o700)
    for folder, destination in folders[1:]:
        members += 1
        for name in sorted(os.listdir(folder)):
            fname = folder.name + "/" + name
            reference = references.get(fname)
            if not isinstance(reference, dict) or fname != str(reference.get("checksum"))[:2] + "/" + str(reference.get("checksum")):
                raise ValueError("pinned file is not in the inventory")
            descriptor = opened(folder / name, os.O_RDONLY)
            with os.fdopen(descriptor, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != reference.get("file_size"):
                    raise ValueError("pinned file differs from the inventory")
                output = None
                if destination is not None:
                    output = os.fdopen(opened(destination / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb")
                sha1, sha256 = hashlib.sha1(), hashlib.sha256()
                try:
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        sha1.update(chunk)
                        sha256.update(chunk)
                        if output is not None:
                            output.write(chunk)
                finally:
                    if output is not None:
                        output.close()
            if sha1.hexdigest() != reference["checksum"] or sha256.hexdigest() != reference.get("sha256"):
                raise ValueError("pinned file differs from the inventory")
            if destination is not None:
                os.chmod(destination / name, info.st_mode & 0o777)
                os.chown(destination / name, owner.st_uid, owner.st_gid)
            seen.add(fname)
            members += 1
            unpacked += info.st_size
    if seen != references.keys():
        raise ValueError("pinned filestore is incomplete")
    for folder, destination in folders:
        if destination is not None:
            os.chmod(destination, folder.stat().st_mode & 0o777)
            os.chown(destination, owner.st_uid, owner.st_gid)
    return members, unpacked
"""


# Run in the script runner: checks every pin, then prints the inventory digest
# that names the pinned filestore, like sha256sum does for an archive.
PINNED_FILESTORE_CHECK_PROGRAM = (
    PINNED_FILESTORE_PROGRAM
    + r"""
import hashlib, json, sys
from pathlib import Path
artifact = Path(sys.argv[1])
inventory = (artifact.parent / "attachments.json").read_bytes()
read_pinned_filestore(artifact, sys.argv[2], json.loads(inventory))
print(hashlib.sha256(inventory).hexdigest())
"""
)
