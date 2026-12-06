"""Bounded evidence for a coherent online Odoo recovery tuple."""

from collections.abc import Mapping
from datetime import datetime
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


DEFAULT_ODOO_BACKUP_ROOT = "/volumes/data/backups/launchplane"


def normalized_odoo_backup_root(value: str) -> str:
    path, allowed = PurePosixPath(value), PurePosixPath(DEFAULT_ODOO_BACKUP_ROOT)
    if (
        not path.is_absolute()
        or ".." in path.parts
        or "\x00" in value
        or (path != allowed and allowed not in path.parents)
    ):
        raise ValueError("Odoo backup root must stay within the dedicated Launchplane backup root")
    return str(path)


def odoo_filestore_artifact_path(
    backup_dir: str, database_name: str, schema_version: object = 3
) -> str:
    """Schema 3 keeps the verified hard-linked pins; earlier captures archived their bytes."""
    suffix = "" if schema_version in (3, "3") else ".tar.gz"
    return f"{backup_dir}/{database_name}-filestore{suffix}"


def odoo_backup_paths_for_record(
    paths: dict[str, str], evidence: Mapping[str, object]
) -> dict[str, str]:
    """Bind a recorded backup to the filestore artifact its own capture schema wrote."""
    if not paths.get("backup_dir"):
        return paths
    return {
        **paths,
        "filestore_archive_path": odoo_filestore_artifact_path(
            paths["backup_dir"], paths["database_name"], evidence.get("schema_version")
        ),
    }


class OdooProdBackupCaptureEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    # For schema 3 the filestore artifact is the pinned directory, named by its inventory.
    schema_version: Literal[2, 3] = 3
    backup_nonce: str = Field(pattern=r"^[0-9a-f]{64}$")
    backup_record_id: str = Field(min_length=1)
    database_name: str = Field(min_length=1)
    database_dump_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    filestore_archive_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    database_dump_size: int = Field(gt=0)
    filestore_archive_size: int = Field(gt=0)
    consistency_protocol: Literal["postgres-exported-snapshot-odoo-hardlinks-v1"]
    postgres_snapshot_id: str = Field(pattern=r"^[0-9A-Fa-f]+-[0-9A-Fa-f]+-[0-9]+$")
    recovery_point_at: str
    image_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    attachment_count: int = Field(ge=0)
    attachment_file_count: int = Field(ge=0)
    attachment_inventory_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _validate_online_tuple(self) -> "OdooProdBackupCaptureEvidence":
        if datetime.fromisoformat(self.recovery_point_at).utcoffset() is None:
            raise ValueError("Online backup recovery point must include its timezone.")
        if self.attachment_file_count > self.attachment_count:
            raise ValueError("Online backup file count exceeds referenced attachments.")
        if (
            self.schema_version == 3
            and self.filestore_archive_sha256 != self.attachment_inventory_sha256
        ):
            raise ValueError("Pinned filestore must be named by its attachment inventory.")
        return self
