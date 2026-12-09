from contextlib import AbstractContextManager, nullcontext
from typing import Any, cast
import unittest
from unittest.mock import patch

from control_plane.contracts.backup_gate_record import BackupGateRecord
from control_plane.contracts.promotion_record import BackupGateEvidence, PromotionRecord
from control_plane.workflows.production_promotion_backup import (
    ProductionPromotionBackupGuard,
    ProductionPromotionBackupStore,
)


def _stub_guard(**kwargs: object) -> AbstractContextManager[ProductionPromotionBackupGuard]:
    store = cast(ProductionPromotionBackupStore, kwargs["record_store"])
    store.write_promotion_record(cast(PromotionRecord, kwargs["pending_promotion"]))
    return nullcontext(
        ProductionPromotionBackupGuard(lambda _phase: None, {"source_lock_status": "held"})
    )


def stub_verified_promotion_backup(
    test: unittest.TestCase, module: str, *, record: bool = False
) -> None:
    """Isolate existing deployment tests; the backup gate has store-backed tests."""
    evidence = BackupGateEvidence(
        status="pass",
        evidence={"backup_record_id": "infrastructure-example", "policy_revision": "1"},
    )

    def verified(**kwargs: object) -> BackupGateEvidence:
        # A verified capture always has its passing record.
        record_id = cast(str, kwargs["backup_record_id"])
        if record and record_id:
            store = cast(Any, kwargs["record_store"])
            store.write_backup_gate_record(
                BackupGateRecord(
                    record_id=record_id,
                    context=cast(str, kwargs["context"]),
                    instance=cast(str, kwargs["instance"]),
                    source="launchplane-production-backup-gate",
                    status="pass",
                    created_at="2026-09-23T03:00:00Z",
                    evidence={"capture_status": "verified"},
                )
            )
        return evidence

    test.enterContext(patch(f"{module}.require_production_promotion_backup", side_effect=verified))
    if module.endswith("odoo_prod_promotion_run"):
        return
    test.enterContext(
        patch(
            f"{module}.production_promotion_backup_guard",
            side_effect=_stub_guard,
        )
    )
