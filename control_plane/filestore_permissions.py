import inspect
import os
from pathlib import Path
import shlex
import stat


def normalize_filestore_permissions(
    filestore: Path, owner: str, mountinfo: Path = Path("/proc/self/mountinfo")
) -> None:
    path = filestore.resolve(strict=True)
    overlay = False
    for line in mountinfo.read_text().splitlines():
        mount, filesystem = line.split(" - ", 1)
        if mount.split()[4] == str(path) and filesystem.split()[0] == "overlay":
            overlay = True
    if overlay:
        metadata = path.stat()
        if owner != f"{metadata.st_uid}:{metadata.st_gid}":
            raise RuntimeError("Overlay filestore ownership differs from its workflow identity.")
        return
    uid, gid = (int(part) for part in owner.split(":"))

    def normalize(entry: str) -> None:
        entry_stat = os.lstat(entry)
        if (entry_stat.st_uid, entry_stat.st_gid) != (uid, gid):
            os.chown(entry, uid, gid, follow_symlinks=False)
            entry_stat = os.lstat(entry)
        if stat.S_ISLNK(entry_stat.st_mode):
            return
        mode = stat.S_IMODE(entry_stat.st_mode)
        wanted = mode | 0o660
        if stat.S_ISDIR(entry_stat.st_mode) or mode & 0o111:
            wanted |= 0o110
        if wanted != mode:
            os.chmod(entry, wanted)

    def fail(error: OSError) -> None:
        raise error

    normalize(str(path))
    for directory, directories, files in os.walk(path, onerror=fail):
        for name in directories + files:
            normalize(os.path.join(directory, name))


FILESTORE_PERMISSION_PROGRAM = (
    "from pathlib import Path\nimport os,stat,sys\n"
    + inspect.getsource(normalize_filestore_permissions)
    + "\nnormalize_filestore_permissions(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))\n"
)


def filestore_permission_shell(mountinfo: Path = Path("/proc/self/mountinfo")) -> str:
    command = shlex.join(["python3", "-I", "-c", FILESTORE_PERMISSION_PROGRAM])
    command += ' "$filestore_database_path" "$target_owner" ' + shlex.quote(str(mountinfo))
    return command.replace("'", "'\"'\"'")


FILESTORE_PERMISSION_SHELL = filestore_permission_shell()
