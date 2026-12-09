from __future__ import annotations

from control_plane.contracts.deployment_record import DeploymentRecord
from control_plane.contracts.provider_schedule import ScheduleMaterializationTooLarge
from control_plane.contracts.release_review import ReleaseReviewDecisionRecord
from control_plane.contracts.odoo_cutover import OdooCutoverPlan
from control_plane.workflows.odoo_cutover import OdooCutoverProvider

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import re
from pathlib import Path
from threading import Event, Thread
import time
from typing import Any, Callable, Protocol, cast

from control_plane.timestamps import utc_now_timestamp as _utc_now_timestamp
from pydantic import BaseModel
from control_plane.lane_movement import LaneMovementRefused
from control_plane.http_error_evidence import log_handled_error_cause
from control_plane.odoo_testing_drill import DrillSkipped, DrillPrerequisite
from control_plane.odoo_testing_restore import read_current_testing_generation
from control_plane.testing_rebuild_service import (
    NativeTestingRebuildPending,
    execute_native_testing_rebuild,
    native_rebuild_effects_started,
)

from control_plane.contracts.odoo_stable_bootstrap import OdooStableBootstrapResult
from control_plane.contracts.dokploy_target_record import DokployTargetRecord
from control_plane.contracts.durable_operation_authorization import (
    RELEASE_DECISION_GRANTS,
    DurableOperationAuthorization,
)
from control_plane.contracts.odoo_prod_backup_restore import OdooProdBackupRestoreResult
from control_plane.contracts.odoo_prod_backup_restore_operation import (
    OdooProdBackupRestoreOperationPhase,
    OdooProdBackupRestoreOperationRecord,
    odoo_prod_backup_restore_operation_is_verification_replay_claim,
)
from control_plane.contracts.odoo_prod_promotion_operation import (
    DEFAULT_ODOO_STABLE_WORKER_MAX_ATTEMPTS as DEFAULT_ODOO_STABLE_WORKER_MAX_ATTEMPTS,
    ODOO_PROD_PROMOTION_SAFE_RETRY_PHASES,
    OdooProdPromotionOperationPhase,
    OdooProdPromotionOperationRecord,
    OdooProdPromotionRunResult,
    odoo_promotion_continuations,
)
from control_plane.contracts.authz_policy_record import LaunchplaneAuthzPolicyRecord
from control_plane.contracts.odoo_prod_rollback_operation import (
    ODOO_PROD_ROLLBACK_SAFE_RETRY_PHASES,
    OdooProdRollbackOperationPhase,
    OdooProdRollbackOperationRecord,
    OdooProdRollbackResult,
)
from control_plane.contracts.odoo_prod_retained_volume_backup_import import (
    OdooProdRetainedVolumeBackupImportApplyRequest,
    OdooProdRetainedVolumeBackupImportPlan,
    OdooProdRetainedVolumeBackupImportResult,
)
from control_plane.contracts.odoo_prod_retained_volume_backup_import_operation import (
    OdooProdRetainedVolumeBackupImportOperationPhase,
    OdooProdRetainedVolumeBackupImportOperationRecord,
)
from control_plane.contracts.odoo_stable_bootstrap_operation import (
    OdooStableBootstrapOperationRecord,
)
from control_plane.contracts.odoo_stable_target_replacement import (
    OdooStableTargetReplacementApplyResult,
)
from control_plane.contracts.odoo_stable_target_replacement_operation import (
    OdooStableTargetReplacementOperationRecord,
    OdooTargetReplacementExecutionFailure,
    TESTING_EXECUTION_FAILURE_KEY,
    safe_error_detail_keys,
)
from control_plane.contracts.odoo_target_replacement_failures import (
    TESTING_RESTORE_REQUIRED_CODE,
    deploy_failure_description,
)
from control_plane.contracts.product_reconcile import ProductReconcileRequestRecord
from control_plane.client_release import (
    ClientReleaseBackoff,
    advance_client_releases,
    client_release_grant_allows,
)
from control_plane.odoo_business_hours import BusinessHoursHeld, require_release_window
from control_plane.odoo_cutover_recovery import (
    CutoverEntryRefusedError,
    cutover_reconciliation_uses_budget,
    operation_cutover,
)
from control_plane.odoo_release_recovery import (
    PRODUCTION_WRITE_KEY,
    odoo_release_wrote_production,
    odoo_release_recovery_source,
    odoo_release_recovery_allows,
    require_odoo_release_recovery_pin,
    odoo_rollback_continuation_allows,
)
from control_plane.storage.postgres import PostgresRecordStore
from control_plane.testing_candidate_release import release_failed_candidate
from control_plane.testing_replacement_recovery import (
    TestingRecoveryStore,
    guard_testing_replacement,
    recover_stranded_testing_replacements,
    service_testing_operation,
)
from control_plane.release_invitation import ReleaseInvitationBackoff, advance_release_invitations
from control_plane.durable_operation_authorization import (
    DurableOperationAuthorizationDeniedError,
    DurableOperationAuthorizationGuard,
    read_active_authz_policy_record,
)
from control_plane.launchplane_reconcile_authorization import (
    TESTING_INSTANCE,
    launchplane_reconcile_authorization_allows,
)
from control_plane.testing_lane_hold import (
    read_staff_testing_hold,
    staff_testing_hold_cancellation,
)
from control_plane.testing_restore_prerequisite import (
    TestingRestoreHistoryStore,
    incomplete_testing_restore,
)
from control_plane.workflows.odoo_stable_bootstrap import (
    OdooStableBootstrapStore,
    execute_odoo_stable_bootstrap,
)
from control_plane.workflows.odoo_prod_backup_restore import (
    OdooProdBackupRestoreStore,
    execute_odoo_prod_backup_restore_apply,
    execute_odoo_prod_backup_restore_verification_replay,
)
from control_plane.workflows.odoo_prod_promotion_run import (
    ODOO_LOGICAL_BACKUP_EFFECT,
    ODOO_PROD_DEPLOY_EFFECT,
    OdooProdPromotionRunStore,
    execute_odoo_prod_promotion_run,
)
from control_plane.workflows.odoo_prod_rollback import execute_odoo_prod_rollback
from control_plane.workflows.odoo_prod_retained_volume_backup_import import (
    OdooProdRetainedVolumeBackupImportStore,
    build_odoo_prod_retained_volume_backup_import_plan,
    execute_odoo_prod_retained_volume_backup_import_apply,
)
from control_plane.workflows.odoo_stable_target_replacement import (
    OdooStableTargetReplacementStore,
    TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE,
    TARGET_REPLACEMENT_DESTRUCTIVE_RESTORE,
    OdooTargetReplacementStageError,
    execute_odoo_stable_target_replacement_apply,
)
from control_plane.release_review import require_unchanged_production_artifact
from control_plane.product_config_authority_events import (
    ConfigAuthorityEventStore,
    config_authority_events_enabled,
    run_product_config_authority_once,
)
from control_plane.product_reconcile import (
    PRODUCT_RECONCILE_LEASE_SECONDS,
    PRODUCT_RECONCILE_SWEEP_SECONDS,
    ProductReconcileStore,
    request_product_reconcile_sweep,
    run_product_reconcile_once,
)

DEFAULT_ODOO_STABLE_WORKER_LEASE_SECONDS = 300
DEFAULT_ODOO_STABLE_WORKER_HEARTBEAT_SECONDS = 60
DEFAULT_ODOO_STABLE_WORKER_POLL_SECONDS = 10
# How often the worker queues the next step of Client releases. Each queueing
# re-reads the release from GitHub, so it is slower than the operation poll.
CLIENT_RELEASE_ADVANCE_SECONDS = 30
DEFAULT_ODOO_STABLE_WORKER_ERROR_BACKOFF_SECONDS = 30
DEFAULT_ODOO_STABLE_WORKER_MAX_CONSECUTIVE_ERRORS = 5
SAFE_BOOTSTRAP_RETRY_PHASES = ("created",)
SAFE_TARGET_REPLACEMENT_RETRY_PHASES = ("created",)
SAFE_PROD_BACKUP_RESTORE_RETRY_PHASES = ("created", "running", "validated")
SAFE_RETAINED_VOLUME_BACKUP_IMPORT_RETRY_PHASES = ("created", "running", "validated")


class OdooStableOperationWorkerStore(Protocol):
    def list_odoo_stable_bootstrap_operation_records(
        self,
        *,
        product: str = "",
        context_name: str = "",
        instance_name: str = "",
        idempotency_key: str = "",
        statuses: tuple[str, ...] = (),
        limit: int | None = None,
    ) -> tuple[OdooStableBootstrapOperationRecord, ...]: ...

    def claim_next_odoo_stable_bootstrap_operation_record(
        self,
        *,
        lease_owner: str,
        lease_expires_at: str,
        claimed_at: str,
    ) -> OdooStableBootstrapOperationRecord | None: ...

    def heartbeat_odoo_stable_bootstrap_operation_record(
        self,
        *,
        operation_id: str,
        lease_owner: str,
        heartbeat_at: str,
        lease_expires_at: str,
    ) -> bool: ...

    def complete_odoo_stable_bootstrap_operation_record(
        self,
        *,
        record: OdooStableBootstrapOperationRecord,
        lease_owner: str,
    ) -> bool: ...

    def recover_expired_odoo_stable_bootstrap_operation_records(
        self,
        *,
        now: str,
        safe_phases: tuple[str, ...],
        max_attempts: int,
    ) -> tuple[str, ...]: ...

    def list_odoo_stable_target_replacement_operation_records(
        self,
        *,
        product: str = "",
        context_name: str = "",
        instance_name: str = "",
        idempotency_key: str = "",
        idempotency_scope: str = "",
        statuses: tuple[str, ...] = (),
        limit: int | None = None,
    ) -> tuple[OdooStableTargetReplacementOperationRecord, ...]: ...

    def claim_next_odoo_stable_target_replacement_operation_record(
        self,
        *,
        lease_owner: str,
        lease_expires_at: str,
        claimed_at: str,
    ) -> OdooStableTargetReplacementOperationRecord | None: ...

    def heartbeat_odoo_stable_target_replacement_operation_record(
        self,
        *,
        operation_id: str,
        lease_owner: str,
        heartbeat_at: str,
        lease_expires_at: str,
    ) -> bool: ...

    def complete_odoo_stable_target_replacement_operation_record(
        self,
        *,
        record: OdooStableTargetReplacementOperationRecord,
        lease_owner: str,
    ) -> bool: ...

    def recover_expired_odoo_stable_target_replacement_operation_records(
        self,
        *,
        now: str,
        safe_phases: tuple[str, ...],
        max_attempts: int,
    ) -> tuple[str, ...]: ...

    def list_odoo_prod_backup_restore_operation_records(
        self,
        *,
        product: str = "",
        context_name: str = "",
        instance_name: str = "",
        idempotency_key: str = "",
        idempotency_scope: str = "",
        statuses: tuple[str, ...] = (),
        limit: int | None = None,
    ) -> tuple[OdooProdBackupRestoreOperationRecord, ...]: ...

    def read_odoo_prod_backup_restore_operation_record(
        self, operation_id: str
    ) -> OdooProdBackupRestoreOperationRecord: ...

    def claim_next_odoo_prod_backup_restore_operation_record(
        self,
        *,
        lease_owner: str,
        lease_expires_at: str,
        claimed_at: str,
    ) -> OdooProdBackupRestoreOperationRecord | None: ...

    def heartbeat_odoo_prod_backup_restore_operation_record(
        self,
        *,
        operation_id: str,
        lease_owner: str,
        heartbeat_at: str,
        lease_expires_at: str,
    ) -> bool: ...

    def checkpoint_odoo_prod_backup_restore_operation_record(
        self,
        *,
        operation_id: str,
        lease_owner: str,
        phase: OdooProdBackupRestoreOperationPhase,
        checkpointed_at: str,
        evidence: dict[str, str],
    ) -> OdooProdBackupRestoreOperationRecord | None: ...

    def complete_odoo_prod_backup_restore_operation_record(
        self,
        *,
        record: OdooProdBackupRestoreOperationRecord,
        lease_owner: str,
    ) -> bool: ...

    def recover_expired_odoo_prod_backup_restore_operation_records(
        self,
        *,
        now: str,
        safe_phases: tuple[str, ...],
        max_attempts: int,
    ) -> tuple[str, ...]: ...

    def requeue_terminal_failed_odoo_prod_backup_restore_operation_record(
        self,
        *,
        operation_id: str,
        queued_at: str,
        authorization: DurableOperationAuthorization,
    ) -> OdooProdBackupRestoreOperationRecord | None: ...

    def list_odoo_prod_retained_volume_backup_import_operation_records(
        self,
        *,
        operation_kind: str = "",
        product: str = "",
        context_name: str = "",
        instance_name: str = "",
        idempotency_key: str = "",
        idempotency_scope: str = "",
        statuses: tuple[str, ...] = (),
        limit: int | None = None,
    ) -> tuple[OdooProdRetainedVolumeBackupImportOperationRecord, ...]: ...

    def read_odoo_prod_retained_volume_backup_import_operation_record(
        self, operation_id: str
    ) -> OdooProdRetainedVolumeBackupImportOperationRecord: ...

    def claim_next_odoo_prod_retained_volume_backup_import_operation_record(
        self,
        *,
        lease_owner: str,
        lease_expires_at: str,
        claimed_at: str,
    ) -> OdooProdRetainedVolumeBackupImportOperationRecord | None: ...

    def heartbeat_odoo_prod_retained_volume_backup_import_operation_record(
        self,
        *,
        operation_id: str,
        lease_owner: str,
        heartbeat_at: str,
        lease_expires_at: str,
    ) -> bool: ...

    def checkpoint_odoo_prod_retained_volume_backup_import_operation_record(
        self,
        *,
        operation_id: str,
        lease_owner: str,
        phase: OdooProdRetainedVolumeBackupImportOperationPhase,
        checkpointed_at: str,
        evidence: dict[str, str],
    ) -> OdooProdRetainedVolumeBackupImportOperationRecord | None: ...

    def complete_odoo_prod_retained_volume_backup_import_operation_record(
        self,
        *,
        record: OdooProdRetainedVolumeBackupImportOperationRecord,
        lease_owner: str,
    ) -> bool: ...

    def recover_expired_odoo_prod_retained_volume_backup_import_operation_records(
        self,
        *,
        now: str,
        safe_phases: tuple[str, ...],
        max_attempts: int,
    ) -> tuple[str, ...]: ...

    def read_dokploy_target_record(
        self, *, context_name: str, instance_name: str
    ) -> DokployTargetRecord: ...


class OdooProdPromotionOperationWorkerStore(Protocol):
    """Database-backed stores also run queued Odoo prod promotions."""

    def read_release_review_decision_record(
        self, *, product: str, record_id: str
    ) -> ReleaseReviewDecisionRecord: ...

    def read_deployment_record(self, record_id: str) -> DeploymentRecord: ...

    def list_odoo_prod_promotion_operation_records(
        self,
        *,
        product: str = "",
        context_name: str = "",
        instance_name: str = "",
        statuses: tuple[str, ...] = (),
        limit: int | None = None,
    ) -> tuple[OdooProdPromotionOperationRecord, ...]: ...

    def read_odoo_prod_promotion_operation_record(
        self, operation_id: str
    ) -> OdooProdPromotionOperationRecord: ...

    def claim_next_odoo_prod_promotion_operation_record(
        self,
        *,
        lease_owner: str,
        lease_expires_at: str,
        claimed_at: str,
    ) -> OdooProdPromotionOperationRecord | None: ...

    def heartbeat_odoo_prod_promotion_operation_record(
        self,
        *,
        operation_id: str,
        lease_owner: str,
        heartbeat_at: str,
        lease_expires_at: str,
    ) -> bool: ...

    def checkpoint_odoo_prod_promotion_operation_record(
        self,
        *,
        operation_id: str,
        lease_owner: str,
        phase: OdooProdPromotionOperationPhase,
        checkpointed_at: str,
        evidence: dict[str, str],
    ) -> OdooProdPromotionOperationRecord | None: ...

    def complete_odoo_prod_promotion_operation_record(
        self,
        *,
        record: OdooProdPromotionOperationRecord,
        lease_owner: str,
    ) -> bool: ...

    def recover_expired_odoo_prod_promotion_operation_records(
        self,
        *,
        now: str,
        safe_phases: tuple[str, ...],
        max_attempts: int,
    ) -> tuple[str, ...]: ...


def _promotion_store(record_store: object) -> OdooProdPromotionOperationWorkerStore | None:
    if callable(getattr(record_store, "claim_next_odoo_prod_promotion_operation_record", None)):
        return cast(OdooProdPromotionOperationWorkerStore, record_store)
    return None


class OdooProdRollbackOperationWorkerStore(Protocol):
    """Database-backed stores also run queued Odoo prod rollbacks."""

    def read_release_review_decision_record(
        self, *, product: str, record_id: str
    ) -> ReleaseReviewDecisionRecord: ...

    def list_odoo_prod_rollback_operation_records(
        self,
        *,
        product: str = "",
        context_name: str = "",
        instance_name: str = "",
        statuses: tuple[str, ...] = (),
        limit: int | None = None,
    ) -> tuple[OdooProdRollbackOperationRecord, ...]: ...

    def read_odoo_prod_rollback_operation_record(
        self, operation_id: str
    ) -> OdooProdRollbackOperationRecord: ...

    def claim_next_odoo_prod_rollback_operation_record(
        self,
        *,
        lease_owner: str,
        lease_expires_at: str,
        claimed_at: str,
    ) -> OdooProdRollbackOperationRecord | None: ...

    def heartbeat_odoo_prod_rollback_operation_record(
        self,
        *,
        operation_id: str,
        lease_owner: str,
        heartbeat_at: str,
        lease_expires_at: str,
    ) -> bool: ...

    def checkpoint_odoo_prod_rollback_operation_record(
        self,
        *,
        operation_id: str,
        lease_owner: str,
        phase: OdooProdRollbackOperationPhase,
        checkpointed_at: str,
        evidence: dict[str, str],
    ) -> OdooProdRollbackOperationRecord | None: ...

    def complete_odoo_prod_rollback_operation_record(
        self,
        *,
        record: OdooProdRollbackOperationRecord,
        lease_owner: str,
    ) -> bool: ...

    def recover_expired_odoo_prod_rollback_operation_records(
        self,
        *,
        now: str,
        safe_phases: tuple[str, ...],
        max_attempts: int,
    ) -> tuple[str, ...]: ...


def _rollback_store(record_store: object) -> OdooProdRollbackOperationWorkerStore | None:
    if callable(getattr(record_store, "claim_next_odoo_prod_rollback_operation_record", None)):
        return cast(OdooProdRollbackOperationWorkerStore, record_store)
    return None


@dataclass(frozen=True)
class OdooStableOperationWorkerResult:
    status: str
    operation_kind: str = ""
    operation_id: str = ""
    recovered_operation_ids: tuple[str, ...] = ()
    terminal_write_committed: bool = False


@dataclass(frozen=True)
class OdooStableOperationLeaseSummary:
    operation_kind: str
    operation_id: str
    product: str
    context: str
    instance: str
    status: str
    phase: str
    attempt: int
    lease_owner: str
    lease_expires_at: str
    heartbeat_at: str
    heartbeat_age_seconds: int | None
    lease_expired: bool


@dataclass(frozen=True)
class OdooStableOperationWorkerStatus:
    status: str
    recorded_at: str
    pending_count: int
    running_count: int
    stalled_count: int
    terminal_count: int
    counts_by_kind_status: dict[str, int]
    operations: tuple[OdooStableOperationLeaseSummary, ...]


@dataclass(frozen=True)
class OdooStableOperationWorkerLoopResult:
    status: str
    iterations: int
    worked_count: int
    idle_count: int
    error_count: int


@dataclass(frozen=True)
class OdooStableOperationReconcileResult:
    reconciled_bootstrap_ids: tuple[str, ...]
    reconciled_replacement_ids: tuple[str, ...]
    reconciled_restore_ids: tuple[str, ...]
    reconciled_retained_import_ids: tuple[str, ...]
    reconciled_promotion_ids: tuple[str, ...] = ()
    reconciled_rollback_ids: tuple[str, ...] = ()


def run_odoo_stable_operation_worker_once(
    *,
    record_store: OdooStableOperationWorkerStore,
    control_plane_root_path: Path,
    lease_owner: str,
    lease_seconds: int = DEFAULT_ODOO_STABLE_WORKER_LEASE_SECONDS,
    heartbeat_seconds: int = DEFAULT_ODOO_STABLE_WORKER_HEARTBEAT_SECONDS,
    max_attempts: int = DEFAULT_ODOO_STABLE_WORKER_MAX_ATTEMPTS,
    cutover_provider_factory: Callable[[OdooCutoverPlan], OdooCutoverProvider] | None = None,
) -> OdooStableOperationWorkerResult:
    normalized_lease_owner = lease_owner.strip()
    if not normalized_lease_owner:
        raise ValueError("Odoo stable operation worker requires lease_owner.")
    if lease_seconds < 1:
        raise ValueError("Odoo stable operation worker lease_seconds must be positive.")
    if heartbeat_seconds < 1:
        raise ValueError("Odoo stable operation worker heartbeat_seconds must be positive.")
    if heartbeat_seconds >= lease_seconds:
        raise ValueError(
            "Odoo stable operation worker heartbeat_seconds must be less than lease_seconds."
        )
    if max_attempts < 1:
        raise ValueError("Odoo stable operation worker max_attempts must be positive.")
    now = _utc_now_timestamp()
    recovered_bootstrap_ids = record_store.recover_expired_odoo_stable_bootstrap_operation_records(
        now=now,
        safe_phases=SAFE_BOOTSTRAP_RETRY_PHASES,
        max_attempts=max_attempts,
    )
    recovered_replacement_ids = (
        record_store.recover_expired_odoo_stable_target_replacement_operation_records(
            now=now,
            safe_phases=SAFE_TARGET_REPLACEMENT_RETRY_PHASES,
            max_attempts=max_attempts,
        )
    )
    recovered_restore_ids = record_store.recover_expired_odoo_prod_backup_restore_operation_records(
        now=now,
        safe_phases=SAFE_PROD_BACKUP_RESTORE_RETRY_PHASES,
        max_attempts=max_attempts,
    )
    recovered_retained_import_ids = (
        record_store.recover_expired_odoo_prod_retained_volume_backup_import_operation_records(
            now=now,
            safe_phases=SAFE_RETAINED_VOLUME_BACKUP_IMPORT_RETRY_PHASES,
            max_attempts=max_attempts,
        )
    )
    promotion_store = _promotion_store(record_store)
    recovered_promotion_ids = (
        promotion_store.recover_expired_odoo_prod_promotion_operation_records(
            now=now,
            safe_phases=ODOO_PROD_PROMOTION_SAFE_RETRY_PHASES,
            max_attempts=max_attempts,
        )
        if promotion_store is not None
        else ()
    )
    rollback_store = _rollback_store(record_store)
    recovered_rollback_ids = (
        rollback_store.recover_expired_odoo_prod_rollback_operation_records(
            now=now,
            safe_phases=ODOO_PROD_ROLLBACK_SAFE_RETRY_PHASES,
            max_attempts=max_attempts,
        )
        if rollback_store is not None
        else ()
    )
    recovered_operation_ids = (
        recovered_bootstrap_ids
        + recovered_restore_ids
        + recovered_retained_import_ids
        + recovered_replacement_ids
        + recovered_promotion_ids
        + recovered_rollback_ids
    )
    recovered_operation_ids += recover_stranded_testing_replacements(
        cast(TestingRecoveryStore, record_store),
        control_plane_root_path,
    )
    claim_started_at = _utc_now_timestamp()
    claim_expires_at = _timestamp_after(claim_started_at, seconds=lease_seconds)
    bootstrap_operation = record_store.claim_next_odoo_stable_bootstrap_operation_record(
        lease_owner=normalized_lease_owner,
        lease_expires_at=claim_expires_at,
        claimed_at=claim_started_at,
    )
    if bootstrap_operation is not None:
        terminal_write_committed = _execute_bootstrap_operation(
            record_store=record_store,
            control_plane_root_path=control_plane_root_path,
            operation=bootstrap_operation,
            lease_owner=normalized_lease_owner,
            lease_seconds=lease_seconds,
            heartbeat_seconds=heartbeat_seconds,
        )
        return OdooStableOperationWorkerResult(
            status="worked",
            operation_kind="odoo_stable_bootstrap",
            operation_id=bootstrap_operation.operation_id,
            recovered_operation_ids=recovered_operation_ids,
            terminal_write_committed=terminal_write_committed,
        )
    restore_operation = record_store.claim_next_odoo_prod_backup_restore_operation_record(
        lease_owner=normalized_lease_owner,
        lease_expires_at=claim_expires_at,
        claimed_at=claim_started_at,
    )
    if restore_operation is not None:
        terminal_write_committed = _execute_prod_backup_restore_operation(
            record_store=record_store,
            control_plane_root_path=control_plane_root_path,
            operation=restore_operation,
            lease_owner=normalized_lease_owner,
            lease_seconds=lease_seconds,
            heartbeat_seconds=heartbeat_seconds,
        )
        return OdooStableOperationWorkerResult(
            status="worked",
            operation_kind="odoo_prod_backup_restore",
            operation_id=restore_operation.operation_id,
            recovered_operation_ids=recovered_operation_ids,
            terminal_write_committed=terminal_write_committed,
        )
    retained_import_operation = (
        record_store.claim_next_odoo_prod_retained_volume_backup_import_operation_record(
            lease_owner=normalized_lease_owner,
            lease_expires_at=claim_expires_at,
            claimed_at=claim_started_at,
        )
    )
    if retained_import_operation is not None:
        terminal_write_committed = _execute_retained_volume_backup_import_operation(
            record_store=record_store,
            control_plane_root_path=control_plane_root_path,
            operation=retained_import_operation,
            lease_owner=normalized_lease_owner,
            lease_seconds=lease_seconds,
            heartbeat_seconds=heartbeat_seconds,
        )
        return OdooStableOperationWorkerResult(
            status="worked",
            operation_kind=(
                "odoo_prod_retained_volume_backup_import_"
                f"{retained_import_operation.operation_kind}"
            ),
            operation_id=retained_import_operation.operation_id,
            recovered_operation_ids=recovered_operation_ids,
            terminal_write_committed=terminal_write_committed,
        )
    promotion_operation = (
        promotion_store.claim_next_odoo_prod_promotion_operation_record(
            lease_owner=normalized_lease_owner,
            lease_expires_at=claim_expires_at,
            claimed_at=claim_started_at,
        )
        if promotion_store is not None
        else None
    )
    if promotion_store is not None and promotion_operation is not None:
        terminal_write_committed = _execute_prod_promotion_operation(
            record_store=promotion_store,
            control_plane_root_path=control_plane_root_path,
            operation=promotion_operation,
            cutover_provider_factory=cutover_provider_factory,
            lease_owner=normalized_lease_owner,
            lease_seconds=lease_seconds,
            heartbeat_seconds=heartbeat_seconds,
        )
        return OdooStableOperationWorkerResult(
            status="worked",
            operation_kind="odoo_prod_promotion",
            operation_id=promotion_operation.operation_id,
            recovered_operation_ids=recovered_operation_ids,
            terminal_write_committed=terminal_write_committed,
        )
    rollback_operation = (
        rollback_store.claim_next_odoo_prod_rollback_operation_record(
            lease_owner=normalized_lease_owner,
            lease_expires_at=claim_expires_at,
            claimed_at=claim_started_at,
        )
        if rollback_store is not None
        else None
    )
    if rollback_store is not None and rollback_operation is not None:
        terminal_write_committed = _execute_prod_rollback_operation(
            record_store=rollback_store,
            control_plane_root_path=control_plane_root_path,
            operation=rollback_operation,
            cutover_provider_factory=cutover_provider_factory,
            lease_owner=normalized_lease_owner,
            lease_seconds=lease_seconds,
            heartbeat_seconds=heartbeat_seconds,
        )
        return OdooStableOperationWorkerResult(
            status="worked",
            operation_kind="odoo_prod_rollback",
            operation_id=rollback_operation.operation_id,
            recovered_operation_ids=recovered_operation_ids,
            terminal_write_committed=terminal_write_committed,
        )
    replacement_operation = record_store.claim_next_odoo_stable_target_replacement_operation_record(
        lease_owner=normalized_lease_owner,
        lease_expires_at=claim_expires_at,
        claimed_at=claim_started_at,
    )
    if replacement_operation is not None:
        terminal_write_committed = _execute_target_replacement_operation(
            record_store=record_store,
            control_plane_root_path=control_plane_root_path,
            operation=replacement_operation,
            lease_owner=normalized_lease_owner,
            lease_seconds=lease_seconds,
            heartbeat_seconds=heartbeat_seconds,
        )
        return OdooStableOperationWorkerResult(
            status="worked",
            operation_kind="odoo_stable_target_replacement",
            operation_id=replacement_operation.operation_id,
            recovered_operation_ids=recovered_operation_ids,
            terminal_write_committed=terminal_write_committed,
        )
    # Held recovery yields to pending release queues. Its persisted delay also
    # survives a worker restart and preserves the provider-attempt budget on denial.
    if (
        promotion_store is not None
        and cutover_provider_factory is not None
        and isinstance(record_store, PostgresRecordStore)
    ):
        promotion_operation = record_store.claim_odoo_cutover_reconciliation_record(
            lease_owner=normalized_lease_owner,
            lease_expires_at=claim_expires_at,
            claimed_at=claim_started_at,
            max_attempts=max_attempts,
        )
        if promotion_operation is not None:
            terminal_write_committed = _execute_prod_promotion_operation(
                record_store=promotion_store,
                control_plane_root_path=control_plane_root_path,
                operation=promotion_operation,
                cutover_provider_factory=cutover_provider_factory,
                lease_owner=normalized_lease_owner,
                lease_seconds=lease_seconds,
                heartbeat_seconds=heartbeat_seconds,
                reconciling=True,
            )
            return OdooStableOperationWorkerResult(
                status="worked",
                operation_kind="odoo_prod_promotion",
                operation_id=promotion_operation.operation_id,
                recovered_operation_ids=recovered_operation_ids,
                terminal_write_committed=terminal_write_committed,
            )
    if (
        rollback_store is not None
        and cutover_provider_factory is not None
        and isinstance(record_store, PostgresRecordStore)
    ):
        rollback_operation = record_store.claim_odoo_cutover_rollback_reconciliation_record(
            lease_owner=normalized_lease_owner,
            lease_expires_at=claim_expires_at,
            claimed_at=claim_started_at,
            max_attempts=max_attempts,
        )
        if rollback_operation is not None:
            terminal_write_committed = _execute_prod_rollback_operation(
                record_store=rollback_store,
                control_plane_root_path=control_plane_root_path,
                operation=rollback_operation,
                cutover_provider_factory=cutover_provider_factory,
                lease_owner=normalized_lease_owner,
                lease_seconds=lease_seconds,
                heartbeat_seconds=heartbeat_seconds,
                reconciling=True,
            )
            return OdooStableOperationWorkerResult(
                status="worked",
                operation_kind="odoo_prod_rollback",
                operation_id=rollback_operation.operation_id,
                recovered_operation_ids=recovered_operation_ids,
                terminal_write_committed=terminal_write_committed,
            )
    # Last, so a real deploy operation always wins over a plan.
    if hasattr(record_store, "claim_next_product_reconcile_request"):
        reconciled = run_product_reconcile_once(
            record_store=cast(ProductReconcileStore, record_store),
            lease_owner=normalized_lease_owner,
            lease_seconds=max(lease_seconds, PRODUCT_RECONCILE_LEASE_SECONDS),
            control_plane_root=control_plane_root_path,
        )
        if reconciled is not None:
            return OdooStableOperationWorkerResult(
                # A reconcile left pending (busy lane, moved PR) waits one poll, not a spin.
                status="idle" if reconciled.state == "pending" else "worked",
                operation_kind="product_reconcile",
                operation_id=reconciled.target_key,
                recovered_operation_ids=recovered_operation_ids,
                terminal_write_committed=True,
            )
    return OdooStableOperationWorkerResult(
        status="idle",
        recovered_operation_ids=recovered_operation_ids,
    )


def reconcile_stale_odoo_stable_operation_records(
    *,
    record_store: OdooStableOperationWorkerStore,
    max_attempts: int = DEFAULT_ODOO_STABLE_WORKER_MAX_ATTEMPTS,
    now: str | None = None,
) -> OdooStableOperationReconcileResult:
    if max_attempts < 1:
        raise ValueError("Odoo stable operation worker max_attempts must be positive.")
    reconciled_at = now or _utc_now_timestamp()
    reconciled_bootstrap_ids = record_store.recover_expired_odoo_stable_bootstrap_operation_records(
        now=reconciled_at,
        safe_phases=SAFE_BOOTSTRAP_RETRY_PHASES,
        max_attempts=max_attempts,
    )
    reconciled_replacement_ids = (
        record_store.recover_expired_odoo_stable_target_replacement_operation_records(
            now=reconciled_at,
            safe_phases=SAFE_TARGET_REPLACEMENT_RETRY_PHASES,
            max_attempts=max_attempts,
        )
    )
    reconciled_restore_ids = (
        record_store.recover_expired_odoo_prod_backup_restore_operation_records(
            now=reconciled_at,
            safe_phases=SAFE_PROD_BACKUP_RESTORE_RETRY_PHASES,
            max_attempts=max_attempts,
        )
    )
    reconciled_retained_import_ids = (
        record_store.recover_expired_odoo_prod_retained_volume_backup_import_operation_records(
            now=reconciled_at,
            safe_phases=SAFE_RETAINED_VOLUME_BACKUP_IMPORT_RETRY_PHASES,
            max_attempts=max_attempts,
        )
    )
    promotion_store = _promotion_store(record_store)
    reconciled_promotion_ids = (
        promotion_store.recover_expired_odoo_prod_promotion_operation_records(
            now=reconciled_at,
            safe_phases=ODOO_PROD_PROMOTION_SAFE_RETRY_PHASES,
            max_attempts=max_attempts,
        )
        if promotion_store is not None
        else ()
    )
    rollback_store = _rollback_store(record_store)
    reconciled_rollback_ids = (
        rollback_store.recover_expired_odoo_prod_rollback_operation_records(
            now=reconciled_at,
            safe_phases=ODOO_PROD_ROLLBACK_SAFE_RETRY_PHASES,
            max_attempts=max_attempts,
        )
        if rollback_store is not None
        else ()
    )
    return OdooStableOperationReconcileResult(
        reconciled_promotion_ids=reconciled_promotion_ids,
        reconciled_rollback_ids=reconciled_rollback_ids,
        reconciled_bootstrap_ids=reconciled_bootstrap_ids,
        reconciled_replacement_ids=reconciled_replacement_ids,
        reconciled_restore_ids=reconciled_restore_ids,
        reconciled_retained_import_ids=reconciled_retained_import_ids,
    )


def run_odoo_stable_operation_worker_loop(
    *,
    record_store: OdooStableOperationWorkerStore,
    control_plane_root_path: Path,
    lease_owner: str,
    lease_seconds: int = DEFAULT_ODOO_STABLE_WORKER_LEASE_SECONDS,
    heartbeat_seconds: int = DEFAULT_ODOO_STABLE_WORKER_HEARTBEAT_SECONDS,
    max_attempts: int = DEFAULT_ODOO_STABLE_WORKER_MAX_ATTEMPTS,
    cutover_provider_factory: Callable[[OdooCutoverPlan], OdooCutoverProvider] | None = None,
    poll_seconds: int = DEFAULT_ODOO_STABLE_WORKER_POLL_SECONDS,
    error_backoff_seconds: int = DEFAULT_ODOO_STABLE_WORKER_ERROR_BACKOFF_SECONDS,
    max_consecutive_errors: int = DEFAULT_ODOO_STABLE_WORKER_MAX_CONSECUTIVE_ERRORS,
    stop_event: Event | None = None,
    max_iterations: int | None = None,
    iteration_callback: Callable[[OdooStableOperationWorkerResult], None] | None = None,
    reconcile_sweep_seconds: int = PRODUCT_RECONCILE_SWEEP_SECONDS,
    monotonic: Callable[[], float] = time.monotonic,
) -> OdooStableOperationWorkerLoopResult:
    if poll_seconds < 1:
        raise ValueError("Odoo stable operation worker poll_seconds must be positive.")
    if error_backoff_seconds < 1:
        raise ValueError("Odoo stable operation worker error_backoff_seconds must be positive.")
    if max_consecutive_errors < 1:
        raise ValueError("Odoo stable operation worker max_consecutive_errors must be positive.")
    if max_iterations is not None and max_iterations < 1:
        raise ValueError("Odoo stable operation worker max_iterations must be positive.")
    worker_stop_event = stop_event or Event()
    iterations = 0
    worked_count = 0
    idle_count = 0
    error_count = 0
    consecutive_errors = 0
    last_sweep_at: float | None = None
    sweep_thread: Thread | None = None
    client_release_stop_event = Event()
    invitation_thread: Thread | None = None
    last_invitation_advance_at: float | None = None
    config_scan_thread: Thread | None = None
    release_backoff = ClientReleaseBackoff()
    invitation_backoff = ReleaseInvitationBackoff()
    rehearsal_resume_thread: Thread | None = None
    last_rehearsal_resume_at: float | None = None

    def resume_rehearsals() -> None:
        from control_plane.rehearsal_deploy_resume import resume_rehearsals as sweep

        try:
            if isinstance(record_store, PostgresRecordStore):
                sweep(record_store, control_plane_root_path, stop_event=worker_stop_event)
        except Exception:
            logging.exception("Rehearsal checkpoint sweep unavailable.")

    def advance_releases() -> None:
        while not worker_stop_event.is_set() and not client_release_stop_event.is_set():
            started_at = time.monotonic()
            try:
                advance_client_releases(
                    store=record_store,
                    control_plane_root=control_plane_root_path,
                    stop_event=worker_stop_event,
                    release_backoff=release_backoff,
                )
            except Exception:
                logging.exception("Client release advance failed.")
            client_release_stop_event.wait(
                max(0.0, CLIENT_RELEASE_ADVANCE_SECONDS - (time.monotonic() - started_at))
            )

    def invite_clients() -> None:
        try:
            advance_release_invitations(
                store=record_store,
                control_plane_root=control_plane_root_path,
                stop_event=worker_stop_event,
                backoff=invitation_backoff,
            )
        except Exception:
            logging.exception("Client release invitation scan failed.")

    def scan_source() -> None:
        try:
            run_product_config_authority_once(
                cast(ConfigAuthorityEventStore, record_store),
                lease_owner,
                control_plane_root=control_plane_root_path,
            )
        except Exception:
            logging.exception("Product config-authority scan failed.")

    def sweep_reconciles() -> None:
        try:
            request_product_reconcile_sweep(
                cast(ProductReconcileStore, record_store),
                _utc_now_timestamp(),
                control_plane_root=control_plane_root_path,
            )
        except Exception:
            logging.exception("Product reconcile sweep failed.")

    client_release_thread = Thread(
        target=advance_releases, name="client-release-advance", daemon=False
    )
    client_release_thread.start()
    try:
        while not worker_stop_event.is_set():
            if max_iterations is not None and iterations >= max_iterations:
                break
            if (
                isinstance(record_store, PostgresRecordStore)
                and (
                    last_rehearsal_resume_at is None
                    or monotonic() - last_rehearsal_resume_at >= poll_seconds
                )
                and (rehearsal_resume_thread is None or not rehearsal_resume_thread.is_alive())
            ):
                last_rehearsal_resume_at = monotonic()
                rehearsal_resume_thread = Thread(
                    target=resume_rehearsals, name="rehearsal-checkpoint-resume", daemon=False
                )
                rehearsal_resume_thread.start()
            if (
                hasattr(record_store, "request_product_reconcile")
                and (
                    last_sweep_at is None or monotonic() - last_sweep_at >= reconcile_sweep_seconds
                )
                and (sweep_thread is None or not sweep_thread.is_alive())
            ):
                last_sweep_at = monotonic()
                sweep_thread = Thread(
                    target=sweep_reconciles, name="product-reconcile-sweep", daemon=False
                )
                sweep_thread.start()
            if (
                last_invitation_advance_at is None
                or monotonic() - last_invitation_advance_at >= CLIENT_RELEASE_ADVANCE_SECONDS
            ) and (invitation_thread is None or not invitation_thread.is_alive()):
                last_invitation_advance_at = monotonic()
                invitation_thread = Thread(
                    target=invite_clients, name="client-release-invitations", daemon=False
                )
                invitation_thread.start()
            try:
                result = run_odoo_stable_operation_worker_once(
                    record_store=record_store,
                    control_plane_root_path=control_plane_root_path,
                    lease_owner=lease_owner,
                    lease_seconds=lease_seconds,
                    heartbeat_seconds=heartbeat_seconds,
                    max_attempts=max_attempts,
                    cutover_provider_factory=cutover_provider_factory,
                )
            except Exception:
                error_count += 1
                consecutive_errors += 1
                logging.exception("Odoo stable operation worker iteration failed.")
                if consecutive_errors >= max_consecutive_errors:
                    raise
                worker_stop_event.wait(timeout=float(error_backoff_seconds))
                continue
            iterations += 1
            consecutive_errors = 0
            if iteration_callback is not None:
                iteration_callback(result)
            try:
                if (
                    not worker_stop_event.is_set()
                    and hasattr(record_store, "claim_next_config_authority_delivery")
                    and (config_scan_thread is None or not config_scan_thread.is_alive())
                    and config_authority_events_enabled(record_store)
                ):
                    config_scan_thread = Thread(
                        target=scan_source, name="product-config-authority", daemon=False
                    )
                    config_scan_thread.start()
            except Exception:
                logging.warning("Product config-authority scan admission unavailable.")
            if result.status == "worked":
                worked_count += 1
                continue
            idle_count += 1
            worker_stop_event.wait(timeout=float(poll_seconds))
    finally:
        # Shutdown must not abandon an admitted promotion/rollback.
        client_release_stop_event.set()
        client_release_thread.join()
        if invitation_thread is not None:
            invitation_thread.join()
        if config_scan_thread is not None:
            config_scan_thread.join()
        if sweep_thread is not None:
            sweep_thread.join()
        if rehearsal_resume_thread is not None:
            rehearsal_resume_thread.join()
    return OdooStableOperationWorkerLoopResult(
        status="stopped" if worker_stop_event.is_set() else "completed",
        iterations=iterations,
        worked_count=worked_count,
        idle_count=idle_count,
        error_count=error_count,
    )


def build_odoo_stable_operation_worker_status(
    *,
    record_store: OdooStableOperationWorkerStore,
    now: str | None = None,
    recent_terminal_limit: int = 10,
) -> OdooStableOperationWorkerStatus:
    if recent_terminal_limit < 0:
        raise ValueError("Odoo stable operation worker recent_terminal_limit cannot be negative.")
    recorded_at = now or _utc_now_timestamp()
    active_bootstrap_records = record_store.list_odoo_stable_bootstrap_operation_records(
        statuses=("pending", "running", "reconciliation_required")
    )
    active_replacement_records = record_store.list_odoo_stable_target_replacement_operation_records(
        statuses=("pending", "running", "reconciliation_required")
    )
    active_restore_records = record_store.list_odoo_prod_backup_restore_operation_records(
        statuses=("pending", "running", "reconciliation_required")
    )
    active_retained_import_records = (
        record_store.list_odoo_prod_retained_volume_backup_import_operation_records(
            statuses=("pending", "running", "reconciliation_required")
        )
    )
    terminal_bootstrap_records = record_store.list_odoo_stable_bootstrap_operation_records(
        statuses=("pass", "fail"),
        limit=recent_terminal_limit,
    )
    terminal_replacement_records = (
        record_store.list_odoo_stable_target_replacement_operation_records(
            statuses=("pass", "fail"),
            limit=recent_terminal_limit,
        )
    )
    terminal_restore_records = record_store.list_odoo_prod_backup_restore_operation_records(
        statuses=("pass", "fail"),
        limit=recent_terminal_limit,
    )
    terminal_retained_import_records = (
        record_store.list_odoo_prod_retained_volume_backup_import_operation_records(
            statuses=("pass", "fail"),
            limit=recent_terminal_limit,
        )
    )
    summaries = (
        tuple(
            _lease_summary(
                operation_kind="odoo_stable_bootstrap",
                record=record,
                recorded_at=recorded_at,
            )
            for record in active_bootstrap_records
        )
        + tuple(
            _lease_summary(
                operation_kind="odoo_prod_backup_restore",
                record=record,
                recorded_at=recorded_at,
            )
            for record in active_restore_records
        )
        + tuple(
            _lease_summary(
                operation_kind=(f"odoo_prod_retained_volume_backup_import_{record.operation_kind}"),
                record=record,
                recorded_at=recorded_at,
            )
            for record in active_retained_import_records
        )
        + tuple(
            _lease_summary(
                operation_kind="odoo_stable_target_replacement",
                record=record,
                recorded_at=recorded_at,
            )
            for record in active_replacement_records
        )
    )
    promotion_store = _promotion_store(record_store)
    active_promotion_records: tuple[OdooProdPromotionOperationRecord, ...] = ()
    terminal_promotion_records: tuple[OdooProdPromotionOperationRecord, ...] = ()
    if promotion_store is not None:
        active_promotion_records = promotion_store.list_odoo_prod_promotion_operation_records(
            statuses=("pending", "running", "reconciliation_required")
        )
        terminal_promotion_records = promotion_store.list_odoo_prod_promotion_operation_records(
            statuses=("pass", "fail"),
            limit=recent_terminal_limit,
        )
    summaries += tuple(
        _lease_summary(operation_kind="odoo_prod_promotion", record=record, recorded_at=recorded_at)
        for record in active_promotion_records
    )
    rollback_store = _rollback_store(record_store)
    active_rollback_records: tuple[OdooProdRollbackOperationRecord, ...] = ()
    terminal_rollback_records: tuple[OdooProdRollbackOperationRecord, ...] = ()
    if rollback_store is not None:
        active_rollback_records = rollback_store.list_odoo_prod_rollback_operation_records(
            statuses=("pending", "running", "reconciliation_required")
        )
        terminal_rollback_records = rollback_store.list_odoo_prod_rollback_operation_records(
            statuses=("pass", "fail"),
            limit=recent_terminal_limit,
        )
    summaries += tuple(
        _lease_summary(operation_kind="odoo_prod_rollback", record=record, recorded_at=recorded_at)
        for record in active_rollback_records
    )
    reconcile_requests = _product_reconcile_requests(record_store)
    summaries += tuple(
        _reconcile_lease_summary(request, recorded_at=recorded_at)
        for request in reconcile_requests
        if request.state in {"pending", "running"}
    )
    counts_by_kind_status: dict[str, int] = {}
    for request in reconcile_requests:
        key = f"product_reconcile:{request.state}"
        counts_by_kind_status[key] = counts_by_kind_status.get(key, 0) + 1
    for kind, records in (
        ("odoo_stable_bootstrap", active_bootstrap_records + terminal_bootstrap_records),
        ("odoo_prod_backup_restore", active_restore_records + terminal_restore_records),
        (
            "odoo_prod_retained_volume_backup_import",
            active_retained_import_records + terminal_retained_import_records,
        ),
        (
            "odoo_stable_target_replacement",
            active_replacement_records + terminal_replacement_records,
        ),
        ("odoo_prod_promotion", active_promotion_records + terminal_promotion_records),
        ("odoo_prod_rollback", active_rollback_records + terminal_rollback_records),
    ):
        for record in records:
            key = f"{kind}:{record.status}"
            counts_by_kind_status[key] = counts_by_kind_status.get(key, 0) + 1
    stalled_count = sum(
        1
        for summary in summaries
        if summary.lease_expired or summary.status == "reconciliation_required"
    )
    pending_count = sum(1 for summary in summaries if summary.status == "pending")
    running_count = sum(1 for summary in summaries if summary.status == "running")
    terminal_count = (
        len(terminal_bootstrap_records)
        + len(terminal_restore_records)
        + len(terminal_retained_import_records)
        + len(terminal_replacement_records)
        + len(terminal_promotion_records)
        + len(terminal_rollback_records)
    )
    return OdooStableOperationWorkerStatus(
        status="stalled" if stalled_count else "ok",
        recorded_at=recorded_at,
        pending_count=pending_count,
        running_count=running_count,
        stalled_count=stalled_count,
        terminal_count=terminal_count,
        counts_by_kind_status=counts_by_kind_status,
        operations=tuple(
            sorted(summaries, key=lambda summary: (summary.status, summary.operation_id))
        ),
    )


def _execute_bootstrap_operation(
    *,
    record_store: OdooStableOperationWorkerStore,
    control_plane_root_path: Path,
    operation: OdooStableBootstrapOperationRecord,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
) -> bool:
    stop_event = Event()
    heartbeat_lost_event = Event()
    heartbeat_thread = _start_bootstrap_heartbeat(
        record_store=record_store,
        operation_id=operation.operation_id,
        lease_owner=lease_owner,
        lease_seconds=lease_seconds,
        heartbeat_seconds=heartbeat_seconds,
        stop_event=stop_event,
        heartbeat_lost_event=heartbeat_lost_event,
    )
    authorization_guard = DurableOperationAuthorizationGuard(
        authorization=operation.authorization,
        policy_record_reader=lambda: read_active_authz_policy_record(record_store),
    )
    try:
        authorization_guard.authorize_execution()
        result = execute_odoo_stable_bootstrap(
            control_plane_root=control_plane_root_path,
            record_store=cast(OdooStableBootstrapStore, record_store),
            request=operation.request,
            provider_effect_checkpoint=authorization_guard.checkpoint_provider_effect,
        )
        if authorization_guard.denial_error is not None:
            raise authorization_guard.denial_error
    except DurableOperationAuthorizationDeniedError as error:
        logging.warning(
            "Odoo stable bootstrap operation %s was denied before provider mutation: %s",
            operation.operation_id,
            error,
        )
        finished_at = _utc_now_timestamp()
        terminal_operation = operation.model_copy(
            update={
                "status": "fail",
                "phase": "failed",
                "updated_at": finished_at,
                "finished_at": finished_at,
                "lease_owner": lease_owner,
                "error_code": error.code,
                "error_message": str(error),
            }
        )
    except Exception as error:
        logging.exception(
            "Odoo stable bootstrap operation %s failed before producing a result.",
            operation.operation_id,
        )
        terminal_operation = operation.model_copy(
            update={
                "status": "fail",
                "phase": "failed",
                "updated_at": _utc_now_timestamp(),
                "finished_at": _utc_now_timestamp(),
                "lease_owner": lease_owner,
                "error_code": _unexpected_error_code(error),
                "error_message": str(error),
            }
        )
    else:
        terminal_operation = _bootstrap_terminal_operation(
            operation=operation,
            result=result,
            lease_owner=lease_owner,
        )
    finally:
        stop_event.set()
        heartbeat_thread.join(timeout=max(float(heartbeat_seconds), 1.0))
    if heartbeat_lost_event.is_set():
        logging.error(
            "Odoo stable bootstrap operation %s lost its lease before terminal write.",
            operation.operation_id,
        )
    return record_store.complete_odoo_stable_bootstrap_operation_record(
        record=terminal_operation,
        lease_owner=lease_owner,
    )


_ERROR_CODE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")


def _unexpected_error_code(error: BaseException) -> str:
    """A code for an error the worker did not expect: the error's own code when it
    has a code-shaped one, otherwise its class name. Never its message."""
    code = getattr(error, "code", "")
    if isinstance(code, str) and _ERROR_CODE_PATTERN.match(code.strip()):
        return code.strip()
    name = re.sub(r"(?<!^)(?=[A-Z])", "_", type(error).__name__).lower()
    return f"unexpected.{name}"[:64]


def _lease_summary(
    *,
    operation_kind: str,
    record: (
        OdooStableBootstrapOperationRecord
        | OdooProdBackupRestoreOperationRecord
        | OdooProdRetainedVolumeBackupImportOperationRecord
        | OdooStableTargetReplacementOperationRecord
        | OdooProdPromotionOperationRecord
        | OdooProdRollbackOperationRecord
    ),
    recorded_at: str,
) -> OdooStableOperationLeaseSummary:
    lease_expired = record.status == "running" and (
        not record.lease_expires_at or record.lease_expires_at <= recorded_at
    )
    heartbeat_age_seconds: int | None = None
    if record.heartbeat_at:
        heartbeat_age_seconds = max(
            int(
                (
                    _parse_timestamp(recorded_at) - _parse_timestamp(record.heartbeat_at)
                ).total_seconds()
            ),
            0,
        )
    return OdooStableOperationLeaseSummary(
        operation_kind=operation_kind,
        operation_id=record.operation_id,
        product=record.product,
        context=record.context,
        instance=record.instance,
        status=record.status,
        phase=record.phase,
        attempt=record.attempt,
        lease_owner=record.lease_owner,
        lease_expires_at=record.lease_expires_at,
        heartbeat_at=record.heartbeat_at,
        heartbeat_age_seconds=heartbeat_age_seconds,
        lease_expired=lease_expired,
    )


def _product_reconcile_requests(
    record_store: object,
) -> tuple[ProductReconcileRequestRecord, ...]:
    list_requests = getattr(record_store, "list_product_reconcile_requests", None)
    if not callable(list_requests):
        return ()
    return tuple(
        request
        for state in ("pending", "running", "failed")
        for request in cast(tuple[ProductReconcileRequestRecord, ...], list_requests(state=state))
    )


def _reconcile_lease_summary(
    request: ProductReconcileRequestRecord, *, recorded_at: str
) -> OdooStableOperationLeaseSummary:
    return OdooStableOperationLeaseSummary(
        operation_kind="product_reconcile",
        operation_id=request.target_key,
        product=request.product,
        context="",
        instance=request.target_kind,
        status=request.state,
        phase=request.state,
        attempt=request.attempt,
        lease_owner=request.lease_owner,
        lease_expires_at=request.lease_expires_at,
        heartbeat_at="",
        heartbeat_age_seconds=None,
        lease_expired=request.state == "running"
        and (not request.lease_expires_at or request.lease_expires_at <= recorded_at),
    )


def _execute_prod_backup_restore_operation(
    *,
    record_store: OdooStableOperationWorkerStore,
    control_plane_root_path: Path,
    operation: OdooProdBackupRestoreOperationRecord,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
) -> bool:
    stop_event = Event()
    heartbeat_lost_event = Event()
    heartbeat_thread = _start_prod_backup_restore_heartbeat(
        record_store=record_store,
        operation_id=operation.operation_id,
        lease_owner=lease_owner,
        lease_seconds=lease_seconds,
        heartbeat_seconds=heartbeat_seconds,
        stop_event=stop_event,
        heartbeat_lost_event=heartbeat_lost_event,
    )
    authorization_guard = DurableOperationAuthorizationGuard(
        authorization=operation.authorization,
        policy_record_reader=lambda: read_active_authz_policy_record(record_store),
    )

    def latest_operation() -> OdooProdBackupRestoreOperationRecord:
        return record_store.read_odoo_prod_backup_restore_operation_record(operation.operation_id)

    def checkpoint_phase(
        phase: OdooProdBackupRestoreOperationPhase,
        evidence: dict[str, str],
    ) -> None:
        if heartbeat_lost_event.is_set():
            raise RuntimeError("Odoo production backup restore lost its lease before checkpoint.")
        checkpointed = record_store.checkpoint_odoo_prod_backup_restore_operation_record(
            operation_id=operation.operation_id,
            lease_owner=lease_owner,
            phase=phase,
            checkpointed_at=_utc_now_timestamp(),
            evidence=evidence,
        )
        if checkpointed is None:
            heartbeat_lost_event.set()
            raise RuntimeError(
                "Odoo production backup restore could not persist its durable checkpoint."
            )

    def checkpoint_provider_effect(
        phase: OdooProdBackupRestoreOperationPhase,
        effect_name: str,
    ) -> None:
        if heartbeat_lost_event.is_set():
            raise RuntimeError(
                "Odoo production backup restore lost its lease before provider mutation."
            )
        authorization_guard.checkpoint_provider_effect(effect_name)
        checkpoint_phase(phase, {"provider_effect": effect_name})

    try:
        authorization_guard.authorize_execution()
        if operation.result is not None:
            if not _is_prod_backup_restore_verification_replay(operation):
                raise RuntimeError(
                    "Odoo production backup restore with prior result evidence requires "
                    "admin reconciliation."
                )
            result = execute_odoo_prod_backup_restore_verification_replay(
                control_plane_root=control_plane_root_path,
                record_store=cast(OdooProdBackupRestoreStore, record_store),
                operation=operation,
                phase_checkpoint=checkpoint_phase,
                provider_effect_checkpoint=checkpoint_provider_effect,
            )
        else:
            result = execute_odoo_prod_backup_restore_apply(
                control_plane_root=control_plane_root_path,
                record_store=cast(OdooProdBackupRestoreStore, record_store),
                operation_id=operation.operation_id,
                request=operation.request,
                phase_checkpoint=checkpoint_phase,
                provider_effect_checkpoint=checkpoint_provider_effect,
            )
        if authorization_guard.denial_error is not None:
            raise authorization_guard.denial_error
    except DurableOperationAuthorizationDeniedError as error:
        logging.warning(
            "Odoo production backup restore operation %s was denied before a provider mutation: %s",
            operation.operation_id,
            error,
        )
        current_operation = latest_operation()
        finished_at = _utc_now_timestamp()
        terminal_operation = current_operation.model_copy(
            update={
                "status": "fail",
                "phase": "failed",
                "updated_at": finished_at,
                "finished_at": finished_at,
                "lease_owner": lease_owner,
                "error_code": error.code,
                "error_message": str(error),
            }
        )
    except Exception as error:
        logging.exception(
            "Odoo production backup restore operation %s failed before producing a result.",
            operation.operation_id,
        )
        current_operation = latest_operation()
        finished_at = _utc_now_timestamp()
        terminal_operation = current_operation.model_copy(
            update={
                "status": "fail",
                "phase": "failed",
                "updated_at": finished_at,
                "finished_at": finished_at,
                "lease_owner": lease_owner,
                "error_code": _unexpected_error_code(error),
                "error_message": str(error),
            }
        )
    else:
        terminal_operation = _prod_backup_restore_terminal_operation(
            operation=latest_operation(),
            result=result,
            lease_owner=lease_owner,
        )
    finally:
        stop_event.set()
        heartbeat_thread.join(timeout=max(float(heartbeat_seconds), 1.0))
    if heartbeat_lost_event.is_set():
        logging.error(
            "Odoo production backup restore operation %s lost its lease before terminal write.",
            operation.operation_id,
        )
    return record_store.complete_odoo_prod_backup_restore_operation_record(
        record=terminal_operation,
        lease_owner=lease_owner,
    )


def _run_release_operation(
    *,
    label: str,
    operation: Any,
    lease_owner: str,
    heartbeat_seconds: int,
    renew_lease: Callable[[str], bool],
    record_phase: Callable[[str, dict[str, str]], Any],
    production_write_phase: str,
    read_current: Callable[[], Any],
    complete: Callable[[Any], bool],
    policy_record_reader: Callable[[], LaunchplaneAuthzPolicyRecord],
    client_release_grant_allows: Callable[[DurableOperationAuthorization], bool],
    boundary_effects: frozenset[str],
    run: Callable[[Callable[[str], None], Callable[[str], None], Callable[[], None]], Any],
    terminal: Callable[[Any, Any], Any],
    retain_denied_hold: Callable[[], bool] = lambda: False,
    reconciling: bool = False,
    attempt_charged: bool = True,
) -> bool:
    stop_event = Event()
    heartbeat_lost_event = Event()
    heartbeat_thread = Thread(
        target=_lease_heartbeat_loop,
        kwargs={
            "renew_lease": renew_lease,
            "heartbeat_seconds": heartbeat_seconds,
            "stop_event": stop_event,
            "heartbeat_lost_event": heartbeat_lost_event,
        },
        name=f"odoo-release-heartbeat-{operation.operation_id}",
        daemon=True,
    )
    heartbeat_thread.start()
    authorization_guard = DurableOperationAuthorizationGuard(
        authorization=operation.authorization,
        policy_record_reader=policy_record_reader,
        client_release_grant_allows=client_release_grant_allows,
    )

    def checkpoint_phase(phase: str) -> None:
        if reconciling:
            dispatch_guard()
            return
        if heartbeat_lost_event.is_set():
            raise RuntimeError(f"{label} lost its lease before a checkpoint.")
        if record_phase(phase, {}) is None:
            heartbeat_lost_event.set()
            raise RuntimeError(f"{label} could not persist its durable checkpoint.")

    def checkpoint_provider_effect(effect_name: str) -> None:
        if heartbeat_lost_event.is_set():
            raise RuntimeError(f"{label} lost its lease before a provider effect.")
        if effect_name in boundary_effects:
            authorization_guard.recheck_provider_effect(effect_name)
        else:
            authorization_guard.checkpoint_provider_effect(effect_name)
        if effect_name == TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE:
            if record_phase(production_write_phase, {PRODUCTION_WRITE_KEY: "true"}) is None:
                heartbeat_lost_event.set()
                raise RuntimeError(f"{label} could not record its first production write.")

    def dispatch_guard() -> None:
        current = read_current()
        if (
            heartbeat_lost_event.is_set()
            or current.status != "running"
            or current.lease_owner != lease_owner
            or not current.lease_expires_at
            or datetime.fromisoformat(current.lease_expires_at.replace("Z", "+00:00"))
            <= datetime.now(timezone.utc)
        ):
            heartbeat_lost_event.set()
            raise RuntimeError(f"{label} lost its original lease before dispatch.")
        authorization_guard.recheck_provider_effect("odoo_cutover_dispatch")

    def failed(error_message: str, error_code: str = "") -> Any:
        finished_at = _utc_now_timestamp()
        return read_current().model_copy(
            update={
                "status": "fail",
                "phase": "failed",
                "updated_at": finished_at,
                "finished_at": finished_at,
                "lease_owner": lease_owner,
                "error_code": error_code,
                "error_message": error_message or f"{label} failed.",
            }
        )

    def denied_hold(error: DurableOperationAuthorizationDeniedError) -> Any:
        return read_current().model_copy(
            update={
                "status": "reconciliation_required",
                "updated_at": _utc_now_timestamp(),
                "finished_at": "",
                "lease_owner": "",
                "lease_expires_at": "",
                "heartbeat_at": "",
                "result": None,
                "attempt": max(operation.attempt - int(attempt_charged), 0),
                "error_code": error.code,
                "error_message": "Unfinished cutover recovery was denied; retain the lane hold without effects.",
            }
        )

    try:
        authorization_guard.authorize_execution()
        result = run(checkpoint_phase, checkpoint_provider_effect, dispatch_guard)
        if authorization_guard.denial_error is not None:
            raise authorization_guard.denial_error
    except DurableOperationAuthorizationDeniedError as error:
        logging.warning("%s operation %s was denied: %s", label, operation.operation_id, error)
        if reconciling or retain_denied_hold():
            terminal_operation = denied_hold(error)
        else:
            terminal_operation = failed(str(error), error.code)
    except BusinessHoursHeld as error:
        terminal_operation = (
            read_current().model_copy(
                update={
                    "status": "reconciliation_required",
                    "lease_owner": "",
                    "lease_expires_at": "",
                    "heartbeat_at": "",
                    "finished_at": "",
                }
            )
            if reconciling
            else _retry_source_order_read(read_current())
        ).model_copy(
            update={
                "error_code": "business_hours_held",
                "error_message": str(error),
                "attempt": max(operation.attempt - int(attempt_charged), 0),
            }
        )
    except Exception as error:
        logging.exception(
            "%s operation %s failed before producing a result.", label, operation.operation_id
        )
        if isinstance(error, CutoverEntryRefusedError):
            terminal_operation = failed(str(error), error.code)
        elif authorization_guard.denial_error is not None and (reconciling or retain_denied_hold()):
            terminal_operation = denied_hold(authorization_guard.denial_error)
        elif (
            not reconciling
            and isinstance(error, LaneMovementRefused)
            and error.code == "source_order_unavailable"
            and not odoo_release_wrote_production(read_current())
        ):
            terminal_operation = _retry_source_order_read(read_current())
        elif reconciling or odoo_release_wrote_production(read_current()):
            terminal_operation = read_current().model_copy(
                update={
                    "status": "reconciliation_required",
                    "updated_at": _utc_now_timestamp(),
                    "finished_at": "",
                    "lease_owner": "",
                    "lease_expires_at": "",
                    "heartbeat_at": "",
                    "result": None,
                    "error_code": "operation_reconciliation_required",
                    "error_message": f"{label} may have changed production; reconcile the provider outcome. {error}",
                }
            )
        else:
            terminal_operation = failed(str(error))
    else:
        terminal_operation = terminal(read_current(), result)
    finally:
        stop_event.set()
        heartbeat_thread.join(timeout=max(float(heartbeat_seconds), 1.0))
    if heartbeat_lost_event.is_set():
        logging.error(
            "%s operation %s lost its lease before terminal write.", label, operation.operation_id
        )
    return complete(terminal_operation)


def _execute_prod_promotion_operation(
    *,
    record_store: OdooProdPromotionOperationWorkerStore,
    control_plane_root_path: Path,
    operation: OdooProdPromotionOperationRecord,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
    cutover_provider_factory: Callable[[OdooCutoverPlan], OdooCutoverProvider] | None = None,
    reconciling: bool = False,
) -> bool:
    def release_authority(authorization: DurableOperationAuthorization) -> bool:
        from control_plane.odoo_release_recovery import odoo_release_continuation_allows

        current = record_store.read_odoo_prod_promotion_operation_record(operation.operation_id)

        return (
            odoo_release_continuation_allows(cast(Any, record_store), current)
            if odoo_release_wrote_production(current)
            and operation_cutover(cast(Any, record_store), current) is not None
            else client_release_grant_allows(record_store, authorization)
        )

    def retain_denied_cutover_hold() -> bool:
        known_write = odoo_release_wrote_production(operation)
        if not known_write:
            known_write = odoo_release_wrote_production(
                record_store.read_odoo_prod_promotion_operation_record(operation.operation_id)
            )
        if not known_write:
            return False
        from control_plane.odoo_cutover_plan import cutover_identity

        try:
            deployment = record_store.read_deployment_record(
                "deployment-cutover-"
                + cutover_identity(
                    operation.product,
                    operation.context,
                    operation.instance,
                    operation.request.request_id,
                )
            )
        except FileNotFoundError:
            return False
        except Exception:
            logging.warning(
                "Original cutover state is unavailable for %s; retain its hold.",
                operation.operation_id,
            )
            return True
        return deployment.odoo_cutover is not None

    def run(
        checkpoint_phase: Callable[[str], None],
        checkpoint_provider_effect: Callable[[str], None],
        dispatch_guard: Callable[[], None],
    ) -> OdooProdPromotionRunResult:
        started = False

        def before_effect(effect_name: str) -> None:
            nonlocal started
            if (
                not odoo_release_wrote_production(
                    record_store.read_odoo_prod_promotion_operation_record(operation.operation_id)
                )
                and not started
                and operation.authorization.grant in RELEASE_DECISION_GRANTS
            ):
                if not isinstance(record_store, PostgresRecordStore):
                    raise ValueError("Scheduled releases require durable storage.")
                profile = record_store.read_product_profile_record(operation.product)
                decision = record_store.read_release_review_decision_record(
                    product=operation.product,
                    record_id=operation.authorization.release_decision_record_id,
                )
                require_release_window(
                    store=record_store,
                    profile=profile,
                    decision=decision,
                    control_plane_root=control_plane_root_path,
                )
            if (
                effect_name == TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE
                and operation.authorization.grant in RELEASE_DECISION_GRANTS
            ):
                if not isinstance(record_store, PostgresRecordStore):
                    raise ValueError("Odoo Client release recovery requires durable storage.")
                require_odoo_release_recovery_pin(record_store, operation)
                if operation.previous_attempt is not None:
                    from control_plane.client_release_odoo_continuation import (
                        require_continued_odoo_target,
                    )

                    require_continued_odoo_target(
                        record_store,
                        control_plane_root_path,
                        record_store.read_odoo_prod_promotion_operation_record(
                            operation.operation_id
                        ),
                    )
            checkpoint_provider_effect(effect_name)
            started = True

        from control_plane.odoo_cutover_recovery import abort_reconciliation_eligible

        recovery_record = (
            operation_cutover(cast(Any, record_store), operation) if reconciling else None
        )
        if reconciling and recovery_record is None:
            raise ValueError("continuation lost its original admitted cutover")
        if recovery_record is not None and recovery_record.step == "complete":
            from control_plane.workflows.odoo_prod_promotion import (
                complete_odoo_cutover_promotion_audit,
                OdooProdPromotionStore,
            )

            if cutover_provider_factory is None:
                raise ValueError("completion audit requires its original provider")
            result = complete_odoo_cutover_promotion_audit(
                store=cast(OdooProdPromotionStore, record_store),
                plan=recovery_record.plan,
                provider=cutover_provider_factory(recovery_record.plan),
                dispatch_guard=dispatch_guard,
            )
            return OdooProdPromotionRunResult.model_validate(
                {
                    **result.model_dump(),
                    "request_id": operation.request.request_id,
                    "input_status": "ready",
                    "run_status": "pass",
                    "backup_status": "pass",
                    "source_git_ref": recovery_record.plan.candidate.source_commit,
                    "image_repository": recovery_record.plan.candidate.image.repository,
                    "image_digest": recovery_record.plan.candidate.image.digest,
                }
            )
        if recovery_record is not None and abort_reconciliation_eligible(recovery_record):
            from control_plane.odoo_cutover_storage import DeploymentStore
            from control_plane.workflows.odoo_cutover_deployment import (
                execute_odoo_cutover_deployment,
            )

            if cutover_provider_factory is None:
                raise ValueError("continuation requires its installed original provider")
            plan = recovery_record.plan
            deployment = record_store.read_deployment_record(
                plan.new.runtime_identity.deployment_record_id
            )
            applied = execute_odoo_cutover_deployment(
                plan=plan,
                record_store=cast(DeploymentStore, record_store),
                provider=cutover_provider_factory(plan),
                context=operation.context,
                instance=operation.instance,
                checkpoint=before_effect,
                abort_only=True,
                dispatch_guard=dispatch_guard,
            )
            finished = record_store.read_deployment_record(deployment.record_id).odoo_cutover
            if finished is None or finished.step != "aborted":
                raise RuntimeError("abort-only continuation retains its unfinished lane hold")
            return OdooProdPromotionRunResult(
                context=operation.context,
                from_instance=operation.request.from_instance,
                to_instance=operation.instance,
                request_id=operation.request.request_id,
                run_status="fail",
                input_status="ready",
                promotion_status="fail",
                deployment_status="fail",
                deployment_record_id=deployment.record_id,
                error_message=applied.error_message,
            )

        operation_now = record_store.read_odoo_prod_promotion_operation_record(
            operation.operation_id
        )
        admitted = (
            operation_cutover(cast(Any, record_store), operation_now)
            if odoo_release_wrote_production(operation_now)
            else None
        )
        return execute_odoo_prod_promotion_run(
            operation_id=operation.operation_id,
            operation_lease_owner=lease_owner,
            control_plane_root=control_plane_root_path,
            state_dir=control_plane_root_path / "state",
            database_url=getattr(record_store, "database_url", None),
            record_store=cast(OdooProdPromotionRunStore, record_store),
            request=operation.request,
            phase_checkpoint=checkpoint_phase,
            provider_effect_checkpoint=before_effect,
            cutover_dispatch_guard=dispatch_guard,
            continuation_plan=admitted.plan if admitted is not None else None,
            hold_uncertain_effects=True,
            cutover_provider_factory=cutover_provider_factory,
            release_decision=record_store.read_release_review_decision_record(
                product=operation.product,
                record_id=operation.authorization.release_decision_record_id,
            )
            if operation.authorization.release_decision_record_id
            else None,
            continuation=odoo_promotion_continuations(operation),
        )

    def terminal(
        current: OdooProdPromotionOperationRecord, result: OdooProdPromotionRunResult
    ) -> OdooProdPromotionOperationRecord:
        passed = result.run_status == "pass"
        return _release_terminal(
            current,
            result=result,
            lease_owner=lease_owner,
            passed=passed,
            error_code="" if passed else f"promotion_{result.run_status}",
            error_message=result.error_message or "Odoo prod promotion failed.",
        )

    if reconciling:
        original_cutover = operation_cutover(cast(Any, record_store), operation)
        if original_cutover is None:
            raise ValueError("native reconciliation lost its original cutover")
        attempt_charged = cutover_reconciliation_uses_budget(original_cutover)
    else:
        attempt_charged = True

    return _run_release_operation(
        label="Odoo prod promotion",
        operation=operation,
        lease_owner=lease_owner,
        heartbeat_seconds=heartbeat_seconds,
        renew_lease=lambda heartbeat_at: (
            record_store.heartbeat_odoo_prod_promotion_operation_record(
                operation_id=operation.operation_id,
                lease_owner=lease_owner,
                heartbeat_at=heartbeat_at,
                lease_expires_at=_timestamp_after(heartbeat_at, seconds=lease_seconds),
            )
        ),
        production_write_phase="promotion_started",
        record_phase=lambda phase, evidence: (
            record_store.checkpoint_odoo_prod_promotion_operation_record(
                operation_id=operation.operation_id,
                lease_owner=lease_owner,
                phase=cast(OdooProdPromotionOperationPhase, phase),
                checkpointed_at=_utc_now_timestamp(),
                evidence=evidence,
            )
        ),
        read_current=lambda: record_store.read_odoo_prod_promotion_operation_record(
            operation.operation_id
        ),
        complete=lambda record: record_store.complete_odoo_prod_promotion_operation_record(
            record=record, lease_owner=lease_owner
        ),
        policy_record_reader=lambda: read_active_authz_policy_record(record_store),
        client_release_grant_allows=release_authority,
        # Authority is read again just before the deploy first writes to the provider,
        # so a hold or newer decision during plan preparation still stops it.
        boundary_effects=frozenset(
            {
                ODOO_LOGICAL_BACKUP_EFFECT,
                ODOO_PROD_DEPLOY_EFFECT,
                TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE,
            }
        ),
        run=run,
        terminal=terminal,
        retain_denied_hold=retain_denied_cutover_hold,
        reconciling=reconciling,
        attempt_charged=attempt_charged,
    )


def _execute_prod_rollback_operation(
    *,
    record_store: OdooProdRollbackOperationWorkerStore,
    control_plane_root_path: Path,
    operation: OdooProdRollbackOperationRecord,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
    cutover_provider_factory: Callable[[OdooCutoverPlan], OdooCutoverProvider] | None = None,
    reconciling: bool = False,
) -> bool:
    from control_plane.odoo_cutover_recovery import rollback_operation_cutover

    def native_cutover() -> bool:
        current = record_store.read_odoo_prod_rollback_operation_record(operation.operation_id)
        return rollback_operation_cutover(cast(Any, record_store), current) is not None

    def retain_denied_native_hold() -> bool:
        current = record_store.read_odoo_prod_rollback_operation_record(operation.operation_id)
        if not odoo_release_recovery_source(current) and not odoo_release_wrote_production(current):
            return False
        try:
            return native_cutover()
        except Exception:
            logging.warning(
                "Original inverse cutover state is unavailable for %s; retain its hold.",
                operation.operation_id,
            )
            return True

    def release_authority(authorization: DurableOperationAuthorization) -> bool:
        current = record_store.read_odoo_prod_rollback_operation_record(operation.operation_id)
        if odoo_release_recovery_source(current):
            return odoo_release_recovery_allows(record_store, current)
        if odoo_release_wrote_production(current) and native_cutover():
            return odoo_rollback_continuation_allows(record_store, current)
        return client_release_grant_allows(record_store, authorization)

    def run(
        checkpoint_phase: Callable[[str], None],
        checkpoint_provider_effect: Callable[[str], None],
        dispatch_guard: Callable[[], None],
    ) -> OdooProdRollbackResult:
        checkpoint_phase("validated")
        started = False

        def before_effect(effect_name: str) -> None:
            nonlocal started
            checkpoint_provider_effect(effect_name)
            if not started:
                if effect_name != TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE:
                    checkpoint_phase("rollback_started")
                started = True

        return execute_odoo_prod_rollback(
            control_plane_root=control_plane_root_path,
            record_store=record_store,
            product=operation.product,
            request=operation.request,
            target=operation.target,
            provider_effect_checkpoint=before_effect,
            cutover_dispatch_guard=dispatch_guard,
            cutover_reconciliation=reconciling,
            hold_uncertain_effects=True,
            cutover_provider_factory=cutover_provider_factory,
            release_decision=record_store.read_release_review_decision_record(
                product=operation.product,
                record_id=operation.authorization.release_decision_record_id,
            )
            if operation.authorization.release_decision_record_id
            else None,
        )

    def terminal(
        current: OdooProdRollbackOperationRecord, result: OdooProdRollbackResult
    ) -> OdooProdRollbackOperationRecord:
        passed = result.rollback_status == "pass"
        return _release_terminal(
            current,
            result=result,
            lease_owner=lease_owner,
            passed=passed,
            error_code="" if passed else "rollback_fail",
            error_message=result.error_message or "Odoo prod rollback failed.",
        )

    return _run_release_operation(
        label="Odoo prod rollback",
        operation=operation,
        lease_owner=lease_owner,
        heartbeat_seconds=heartbeat_seconds,
        renew_lease=lambda heartbeat_at: record_store.heartbeat_odoo_prod_rollback_operation_record(
            operation_id=operation.operation_id,
            lease_owner=lease_owner,
            heartbeat_at=heartbeat_at,
            lease_expires_at=_timestamp_after(heartbeat_at, seconds=lease_seconds),
        ),
        production_write_phase="rollback_started",
        record_phase=lambda phase, evidence: (
            record_store.checkpoint_odoo_prod_rollback_operation_record(
                operation_id=operation.operation_id,
                lease_owner=lease_owner,
                phase=cast(OdooProdRollbackOperationPhase, phase),
                checkpointed_at=_utc_now_timestamp(),
                evidence=evidence,
            )
        ),
        read_current=lambda: record_store.read_odoo_prod_rollback_operation_record(
            operation.operation_id
        ),
        complete=lambda record: record_store.complete_odoo_prod_rollback_operation_record(
            record=record, lease_owner=lease_owner
        ),
        policy_record_reader=lambda: read_active_authz_policy_record(record_store),
        client_release_grant_allows=release_authority,
        boundary_effects=frozenset(),
        run=run,
        terminal=terminal,
        retain_denied_hold=retain_denied_native_hold,
        reconciling=reconciling,
        attempt_charged=not reconciling,
    )


def _release_terminal[ReleaseRecord: BaseModel](
    current: ReleaseRecord,
    *,
    result: object,
    lease_owner: str,
    passed: bool,
    error_code: str,
    error_message: str,
) -> ReleaseRecord:
    finished_at = _utc_now_timestamp()
    return current.model_copy(
        update={
            "status": "pass" if passed else "fail",
            "phase": "completed" if passed else "failed",
            "updated_at": finished_at,
            "finished_at": finished_at,
            "lease_owner": lease_owner,
            "result": result,
            "error_code": error_code,
            "error_message": "" if passed else error_message,
        }
    )


def _lease_heartbeat_loop(
    *,
    renew_lease: Callable[[str], bool],
    heartbeat_seconds: int,
    stop_event: Event,
    heartbeat_lost_event: Event,
) -> None:
    while not stop_event.wait(timeout=float(heartbeat_seconds)):
        if not renew_lease(_utc_now_timestamp()):
            heartbeat_lost_event.set()
            return


def _execute_retained_volume_backup_import_operation(
    *,
    record_store: OdooStableOperationWorkerStore,
    control_plane_root_path: Path,
    operation: OdooProdRetainedVolumeBackupImportOperationRecord,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
) -> bool:
    stop_event = Event()
    heartbeat_lost_event = Event()
    heartbeat_thread = _start_retained_volume_backup_import_heartbeat(
        record_store=record_store,
        operation_id=operation.operation_id,
        lease_owner=lease_owner,
        lease_seconds=lease_seconds,
        heartbeat_seconds=heartbeat_seconds,
        stop_event=stop_event,
        heartbeat_lost_event=heartbeat_lost_event,
    )
    authorization_guard = DurableOperationAuthorizationGuard(
        authorization=operation.authorization,
        policy_record_reader=lambda: read_active_authz_policy_record(record_store),
    )

    def latest_operation() -> OdooProdRetainedVolumeBackupImportOperationRecord:
        return record_store.read_odoo_prod_retained_volume_backup_import_operation_record(
            operation.operation_id
        )

    def checkpoint_phase(
        phase: OdooProdRetainedVolumeBackupImportOperationPhase,
        evidence: dict[str, str],
    ) -> None:
        if heartbeat_lost_event.is_set():
            raise RuntimeError(
                "Odoo retained-volume backup import lost its lease before checkpoint."
            )
        checkpointed = (
            record_store.checkpoint_odoo_prod_retained_volume_backup_import_operation_record(
                operation_id=operation.operation_id,
                lease_owner=lease_owner,
                phase=phase,
                checkpointed_at=_utc_now_timestamp(),
                evidence=evidence,
            )
        )
        if checkpointed is None:
            heartbeat_lost_event.set()
            raise RuntimeError(
                "Odoo retained-volume backup import could not persist its durable checkpoint."
            )

    def checkpoint_provider_effect(
        phase: OdooProdRetainedVolumeBackupImportOperationPhase,
        effect_name: str,
    ) -> None:
        if heartbeat_lost_event.is_set():
            raise RuntimeError(
                "Odoo retained-volume backup import lost its lease before provider mutation."
            )
        authorization_guard.checkpoint_provider_effect(effect_name)
        checkpoint_phase(phase, {"provider_effect": effect_name})

    try:
        authorization_guard.authorize_execution()
        if operation.operation_kind == "plan":
            if isinstance(operation.request, OdooProdRetainedVolumeBackupImportApplyRequest):
                raise TypeError("Retained-volume plan operation carried an apply request.")
            result: (
                OdooProdRetainedVolumeBackupImportPlan | OdooProdRetainedVolumeBackupImportResult
            ) = build_odoo_prod_retained_volume_backup_import_plan(
                control_plane_root=control_plane_root_path,
                record_store=cast(OdooProdRetainedVolumeBackupImportStore, record_store),
                operation_id=operation.operation_id,
                request=operation.request,
                phase_checkpoint=checkpoint_phase,
                provider_effect_checkpoint=checkpoint_provider_effect,
            )
        else:
            if (
                not isinstance(operation.request, OdooProdRetainedVolumeBackupImportApplyRequest)
                or operation.plan is None
            ):
                raise TypeError("Retained-volume apply operation lacks its reviewed plan.")
            result = execute_odoo_prod_retained_volume_backup_import_apply(
                control_plane_root=control_plane_root_path,
                record_store=cast(OdooProdRetainedVolumeBackupImportStore, record_store),
                operation_id=operation.operation_id,
                reviewed_plan=operation.plan,
                request=operation.request,
                phase_checkpoint=checkpoint_phase,
                provider_effect_checkpoint=checkpoint_provider_effect,
            )
        if authorization_guard.denial_error is not None:
            raise authorization_guard.denial_error
    except DurableOperationAuthorizationDeniedError as error:
        logging.warning(
            "Odoo retained-volume backup import operation %s was denied before a provider mutation: %s",
            operation.operation_id,
            error,
        )
        current_operation = latest_operation()
        finished_at = _utc_now_timestamp()
        terminal_operation = current_operation.model_copy(
            update={
                "status": "fail",
                "phase": "failed",
                "updated_at": finished_at,
                "finished_at": finished_at,
                "lease_owner": lease_owner,
                "error_code": error.code,
                "error_message": str(error),
            }
        )
    except Exception as error:
        logging.exception(
            "Odoo retained-volume backup import operation %s failed before producing a result.",
            operation.operation_id,
        )
        current_operation = latest_operation()
        finished_at = _utc_now_timestamp()
        terminal_operation = current_operation.model_copy(
            update={
                "status": "fail",
                "phase": "failed",
                "updated_at": finished_at,
                "finished_at": finished_at,
                "lease_owner": lease_owner,
                "error_code": _unexpected_error_code(error),
                "error_message": str(error),
            }
        )
    else:
        terminal_operation = _retained_volume_backup_import_terminal_operation(
            operation=latest_operation(),
            result=result,
            lease_owner=lease_owner,
        )
    finally:
        stop_event.set()
        heartbeat_thread.join(timeout=max(float(heartbeat_seconds), 1.0))
    if heartbeat_lost_event.is_set():
        logging.error(
            "Odoo retained-volume backup import operation %s lost its lease before terminal write.",
            operation.operation_id,
        )
    return record_store.complete_odoo_prod_retained_volume_backup_import_operation_record(
        record=terminal_operation,
        lease_owner=lease_owner,
    )


def _execute_target_replacement_operation(
    *,
    record_store: OdooStableOperationWorkerStore,
    control_plane_root_path: Path,
    operation: OdooStableTargetReplacementOperationRecord,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
) -> bool:
    committed = _execute_target_replacement_under_guard(
        record_store=record_store,
        control_plane_root_path=control_plane_root_path,
        operation=operation,
        lease_owner=lease_owner,
        lease_seconds=lease_seconds,
        heartbeat_seconds=heartbeat_seconds,
    )
    if committed and isinstance(record_store, PostgresRecordStore):
        _release_failed_testing_candidate(
            record_store, control_plane_root_path, operation.operation_id
        )
    return committed


def _release_failed_testing_candidate(
    store: PostgresRecordStore, root: Path, operation_id: str
) -> None:
    # noinspection PyBroadException
    try:
        release_failed_candidate(store, root, operation_id)
    except Exception:
        logging.exception(
            "Automatic release of failed testing candidate %s is unavailable.", operation_id
        )


def _execute_target_replacement_under_guard(
    *,
    record_store: OdooStableOperationWorkerStore,
    control_plane_root_path: Path,
    operation: OdooStableTargetReplacementOperationRecord,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
) -> bool:
    if not service_testing_operation(operation):
        return _execute_target_replacement_with_checkpoint(
            record_store=record_store,
            control_plane_root_path=control_plane_root_path,
            operation=operation,
            lease_owner=lease_owner,
            lease_seconds=lease_seconds,
            heartbeat_seconds=heartbeat_seconds,
        )

    def authorize_effect(name: str) -> None:
        # The normal authorization guard below also checks active product authority.
        authorization = operation.authorization
        assert authorization is not None
        if not launchplane_reconcile_authorization_allows(
            authorization=authorization,
            product=operation.product,
            context=operation.context,
            instances=(operation.instance,),
            record_store=record_store,
        ):
            raise RuntimeError("Testing replacement no longer has service authority.")

    with guard_testing_replacement(
        cast(TestingRecoveryStore, record_store),
        operation,
        lease_owner,
        authorize_effect,
    ) as checkpoint:
        return _execute_target_replacement_with_checkpoint(
            record_store=record_store,
            control_plane_root_path=control_plane_root_path,
            operation=operation,
            lease_owner=lease_owner,
            lease_seconds=lease_seconds,
            heartbeat_seconds=heartbeat_seconds,
            execution_checkpoint=checkpoint,
        )


def _execute_target_replacement_with_checkpoint(
    *,
    record_store: OdooStableOperationWorkerStore,
    control_plane_root_path: Path,
    operation: OdooStableTargetReplacementOperationRecord,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
    execution_checkpoint: Callable[[str], None] | None = None,
) -> bool:
    from control_plane.service_bootstrap import _bearer_identity_config_from_env
    from control_plane.service_agent_identities import load_service_agent_identities
    from control_plane.service_auth import BearerIdentityConfig
    from control_plane.testing_rebuild_authorization import (
        director_testing_rebuild_authorization_allows,
    )

    stop_event = Event()
    heartbeat_lost_event = Event()
    heartbeat_thread = _start_target_replacement_heartbeat(
        record_store=record_store,
        operation_id=operation.operation_id,
        lease_owner=lease_owner,
        lease_seconds=lease_seconds,
        heartbeat_seconds=heartbeat_seconds,
        stop_event=stop_event,
        heartbeat_lost_event=heartbeat_lost_event,
    )
    authorization_guard = DurableOperationAuthorizationGuard(
        authorization=operation.authorization,
        policy_record_reader=lambda: read_active_authz_policy_record(record_store),
        reconcile_grant_allows=lambda authorization: (
            operation.request.instance == TESTING_INSTANCE
            and launchplane_reconcile_authorization_allows(
                authorization=authorization,
                product=operation.product,
                context=operation.context,
                instances=(operation.instance,),
                record_store=record_store,
            )
        ),
        director_testing_rebuild_allows=lambda authorization: (
            director_testing_rebuild_authorization_allows(
                authorization=authorization,
                operation=operation,
                store=record_store,
                config=load_service_agent_identities(
                    store=record_store, bootstrap=_bearer_identity_config_from_env()
                )
                if isinstance(record_store, PostgresRecordStore)
                else BearerIdentityConfig(),
            )
        ),
    )

    def checkpoint_provider_effect(phase: str) -> None:
        from control_plane.odoo_testing_drill import require_drill_checkpoint

        require_drill_checkpoint(record_store, operation)
        if execution_checkpoint is not None:
            execution_checkpoint(phase)
        elif phase in {
            TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE,
            TARGET_REPLACEMENT_DESTRUCTIVE_RESTORE,
        }:
            authorization_guard.recheck_provider_effect(phase)
        else:
            authorization_guard.checkpoint_provider_effect(phase)

    try:
        authorization_guard.authorize_execution()
        if _reconcile_deploy_is_held(record_store=record_store, operation=operation):
            raise _StaffTestingHoldError
        if operation.is_native_testing_rebuild:
            if not isinstance(record_store, PostgresRecordStore):
                raise ValueError("Native testing rebuilds require the shared service record store.")
            result = execute_native_testing_rebuild(
                root=control_plane_root_path,
                store=record_store,
                operation=operation,
                authorize=authorization_guard.recheck_provider_effect,
                lease_owner=lease_owner,
            )
        else:
            if (
                service_testing_operation(operation)
                and operation.request.data_source_mode == "existing"
                and incomplete_testing_restore(
                    cast(TestingRestoreHistoryStore, record_store),
                    context=operation.context,
                    instance=operation.instance,
                    generation=read_current_testing_generation(
                        record_store,
                        product=operation.product,
                        context=operation.context,
                        instance=operation.instance,
                    ),
                )
                is not None
            ):
                raise OdooTargetReplacementStageError(
                    TESTING_RESTORE_REQUIRED_CODE,
                    deploy_failure_description(TESTING_RESTORE_REQUIRED_CODE),
                )
            if isinstance(record_store, PostgresRecordStore):
                from control_plane.odoo_testing_storage import prepare_drill_storage

                prepare_drill_storage(
                    record_store,
                    operation,
                    control_plane_root_path,
                    checkpoint=lambda: authorization_guard.recheck_provider_effect(
                        TARGET_REPLACEMENT_DESTRUCTIVE_RESTORE
                    ),
                )
                record_store.activate_odoo_testing_drill(operation, time.time())
            require_unchanged_production_artifact(
                record_store=record_store,
                product=operation.product,
                instance=operation.request.instance,
                artifact_id=operation.request.artifact_id,
            )
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=control_plane_root_path,
                record_store=cast(OdooStableTargetReplacementStore, record_store),
                request=operation.request,
                provider_effect_checkpoint=checkpoint_provider_effect,
                operation_id=operation.operation_id,
                operation_lease_owner=lease_owner,
                hold_uncertain_effects=execution_checkpoint is not None,
                before_records_commit=(
                    (lambda: execution_checkpoint("target_replacement_records_commit"))
                    if execution_checkpoint is not None
                    else None
                ),
            )
        if authorization_guard.denial_error is not None:
            raise authorization_guard.denial_error
    except (_StaffTestingHoldError, DrillSkipped) as error:
        logging.info(
            "Odoo stable target replacement operation %s was cancelled by lane protection: %s",
            operation.operation_id,
            str(error) if isinstance(error, DrillSkipped) else "staff_testing_hold",
        )
        finished_at = _utc_now_timestamp()
        terminal_operation = operation.model_copy(
            update={
                "status": "cancelled",
                "phase": "cancelled",
                "updated_at": finished_at,
                "finished_at": finished_at,
                "lease_owner": lease_owner,
                "cancellation": staff_testing_hold_cancellation(finished_at).model_copy(
                    update={"reason": str(error)} if isinstance(error, DrillSkipped) else {}
                ),
            }
        )
    except (DurableOperationAuthorizationDeniedError, ScheduleMaterializationTooLarge) as error:
        logging.warning(
            "Odoo stable target replacement operation %s was refused at a provider boundary: %s",
            operation.operation_id,
            error,
        )
        finished_at = _utc_now_timestamp()
        held_native_rebuild = (
            operation.is_native_testing_rebuild
            and isinstance(record_store, PostgresRecordStore)
            and record_store.native_testing_rebuild_requires_reconciliation(operation)
        )
        terminal_operation = operation.model_copy(
            update={
                "status": "reconciliation_required" if held_native_rebuild else "fail",
                "phase": operation.phase if held_native_rebuild else "failed",
                "updated_at": finished_at,
                "finished_at": "" if held_native_rebuild else finished_at,
                "lease_owner": "" if held_native_rebuild else lease_owner,
                "lease_expires_at": "" if held_native_rebuild else operation.lease_expires_at,
                "heartbeat_at": "" if held_native_rebuild else operation.heartbeat_at,
                "error_code": error.code,
                "error_message": str(error),
            }
        )
    except Exception as error:
        storage_pending = (
            isinstance(error, DrillPrerequisite)
            and error.code == "testing_storage_reconciliation_pending"
        )
        rebuild_pending = operation.is_native_testing_rebuild and (
            isinstance(error, (NativeTestingRebuildPending, TimeoutError))
            or (
                isinstance(record_store, PostgresRecordStore)
                and native_rebuild_effects_started(record_store, operation)
            )
        )
        rebuild_held = (
            not rebuild_pending
            and operation.is_native_testing_rebuild
            and isinstance(record_store, PostgresRecordStore)
            and record_store.native_testing_rebuild_requires_reconciliation(operation)
        )
        rebuild_message = (
            str(error)
            if isinstance(error, NativeTestingRebuildPending)
            else f"Continue observing the original testing effects after {type(error).__name__}."
        )
        if rebuild_pending:
            log_handled_error_cause(
                error, operation.runner_trace_id, operation_id=operation.operation_id
            )
            logging.warning(
                "Native testing rebuild %s remains pending: %s",
                operation.operation_id,
                rebuild_message,
            )
        elif storage_pending:
            logging.info("Odoo testing storage reconciliation will continue in the worker queue.")
        else:
            logging.exception(
                "Odoo stable target replacement operation %s failed before producing a result.",
                operation.operation_id,
            )
        terminal_operation = (
            _retry_source_order_read(
                operation,
                code="testing_rebuild_observation_pending",
                message=rebuild_message,
            )
            if rebuild_pending
            else _retry_source_order_read(
                operation,
                code="testing_storage_reconciliation_pending",
                message="Continue bounded storage reconciliation before selecting a new copy.",
            )
            if storage_pending
            else _retry_source_order_read(operation)
            if isinstance(error, LaneMovementRefused) and error.code == "source_order_unavailable"
            else operation.model_copy(
                update={
                    "status": "reconciliation_required" if rebuild_held else "fail",
                    "phase": operation.phase if rebuild_held else "failed",
                    "updated_at": _utc_now_timestamp(),
                    "finished_at": "" if rebuild_held else _utc_now_timestamp(),
                    "lease_owner": "" if rebuild_held else lease_owner,
                    "lease_expires_at": "" if rebuild_held else operation.lease_expires_at,
                    "heartbeat_at": "" if rebuild_held else operation.heartbeat_at,
                    "error_code": _unexpected_error_code(error),
                    "error_message": str(error),
                    "error_detail_keys": (
                        safe_error_detail_keys(error.detail_keys)
                        if isinstance(error, OdooTargetReplacementStageError)
                        else ()
                    ),
                }
            )
        )
    else:
        terminal_operation = _target_replacement_terminal_operation(
            operation=operation,
            result=result,
            lease_owner=lease_owner,
        )
    finally:
        stop_event.set()
        heartbeat_thread.join(timeout=max(float(heartbeat_seconds), 1.0))
    if heartbeat_lost_event.is_set():
        logging.error(
            "Odoo stable target replacement operation %s lost its lease before terminal write.",
            operation.operation_id,
        )
    if execution_checkpoint is not None and terminal_operation.status != "pass":
        current = cast(
            TestingRecoveryStore, record_store
        ).read_odoo_stable_target_replacement_operation_record(operation.operation_id)
        if current.recovery_journal is not None and current.recovery_journal.effects:
            failure = OdooTargetReplacementExecutionFailure(
                error_code=terminal_operation.error_code,
                error_message=terminal_operation.error_message,
                error_detail_keys=terminal_operation.error_detail_keys,
                deployment_record_id=terminal_operation.deployment_record_id,
                result=terminal_operation.result,
            )
            journal = current.recovery_journal.model_copy(
                update={
                    "inspection": {
                        **current.recovery_journal.inspection,
                        TESTING_EXECUTION_FAILURE_KEY: failure.model_dump_json(),
                    }
                }
            )
            # Commit evidence under the live executor's lease before the fence.
            # Existing completion storage preserves the latest running journal.
            if not record_store.complete_odoo_stable_target_replacement_operation_record(
                record=current.model_copy(update={"recovery_journal": journal}),
                lease_owner=lease_owner,
            ):
                return False
            terminal_operation = current.model_copy(
                update={
                    "status": "reconciliation_required",
                    "updated_at": _utc_now_timestamp(),
                    "finished_at": "",
                    "lease_owner": "",
                    "lease_expires_at": "",
                    "heartbeat_at": "",
                    "result": None,
                    "cancellation": None,
                    "deployment_record_id": terminal_operation.deployment_record_id,
                    "error_code": "operation_reconciliation_required",
                    "error_message": "Testing provider effects require proved-safe reconciliation before retry.",
                }
            )
    if operation.is_native_testing_rebuild and terminal_operation.status == "fail":
        terminal_operation = terminal_operation.model_copy(
            update={"lease_expires_at": terminal_operation.finished_at}
        )
    if execution_checkpoint is not None and isinstance(record_store, PostgresRecordStore):
        return record_store.complete_odoo_stable_target_replacement_operation_record(
            record=terminal_operation, lease_owner=lease_owner, restore_unstarted_drill=True
        )
    return record_store.complete_odoo_stable_target_replacement_operation_record(
        record=terminal_operation,
        lease_owner=lease_owner,
    )


class _StaffTestingHoldError(Exception):
    """A reconcile deploy reached a testing lane that site staff hold; nothing ran."""


def _retry_source_order_read(
    operation: Any,
    *,
    code: str = "lane_movement.source_order_unavailable",
    message: str = "Source history could not be read; retry before any provider write.",
) -> Any:
    """Keep source reads or the caller's fenced effect observation in the queue."""
    return operation.model_copy(
        update={
            "status": "pending",
            "phase": operation.phase if getattr(operation, "checkpoints", ()) else "created",
            "updated_at": _utc_now_timestamp(),
            "finished_at": "",
            "lease_owner": "",
            "lease_expires_at": "",
            "heartbeat_at": "",
            "error_code": code,
            "error_message": message,
            "result": None,
        }
    )


def _reconcile_deploy_is_held(
    *,
    record_store: OdooStableOperationWorkerStore,
    operation: OdooStableTargetReplacementOperationRecord,
) -> bool:
    """Only Launchplane's own reconcile deploys wait on a hold; an admin's deploy runs."""
    authorization = operation.authorization
    if authorization is None or authorization.grant != "launchplane_reconcile":
        return False
    return read_staff_testing_hold(record_store=record_store, context=operation.context) is not None


def _bootstrap_terminal_operation(
    *,
    operation: OdooStableBootstrapOperationRecord,
    result: OdooStableBootstrapResult,
    lease_owner: str,
) -> OdooStableBootstrapOperationRecord:
    finished_at = _utc_now_timestamp()
    passed = _bootstrap_result_passed(result)
    return operation.model_copy(
        update={
            "status": "pass" if passed else "fail",
            "phase": "completed" if passed else "failed",
            "deployment_record_id": result.deployment_record_id,
            "updated_at": finished_at,
            "finished_at": finished_at,
            "lease_owner": lease_owner,
            "result": result,
            "error_code": "",
            "error_message": ""
            if passed
            else (result.error_message or "Odoo stable bootstrap failed."),
        }
    )


def _target_replacement_terminal_operation(
    *,
    operation: OdooStableTargetReplacementOperationRecord,
    result: OdooStableTargetReplacementApplyResult,
    lease_owner: str,
) -> OdooStableTargetReplacementOperationRecord:
    finished_at = _utc_now_timestamp()
    passed = _target_replacement_result_passed(result)
    return operation.model_copy(
        update={
            "status": "pass" if passed else "fail",
            "phase": "completed" if passed else "failed",
            "deployment_record_id": result.deployment_record_id,
            "updated_at": finished_at,
            "finished_at": finished_at,
            "lease_owner": lease_owner,
            "result": result,
            "error_code": "" if passed else result.error_code,
            "error_message": ""
            if passed
            else (result.error_message or "Odoo stable target replacement failed."),
            "error_detail_keys": () if passed else result.error_detail_keys,
            "error_description": ("" if passed else deploy_failure_description(result.error_code)),
        }
    )


def _prod_backup_restore_terminal_operation(
    *,
    operation: OdooProdBackupRestoreOperationRecord,
    result: OdooProdBackupRestoreResult,
    lease_owner: str,
) -> OdooProdBackupRestoreOperationRecord:
    finished_at = _utc_now_timestamp()
    passed = result.restore_status == "pass"
    return operation.model_copy(
        update={
            "status": "pass" if passed else "fail",
            "phase": "completed" if passed else "failed",
            "deployment_record_id": result.deployment_record_id,
            "updated_at": finished_at,
            "finished_at": finished_at,
            "lease_owner": lease_owner,
            "result": result,
            "error_code": "",
            "error_message": ""
            if passed
            else (result.error_message or "Odoo production backup restore failed."),
        }
    )


def _is_prod_backup_restore_verification_replay(
    operation: OdooProdBackupRestoreOperationRecord,
) -> bool:
    return odoo_prod_backup_restore_operation_is_verification_replay_claim(operation)


def _retained_volume_backup_import_terminal_operation(
    *,
    operation: OdooProdRetainedVolumeBackupImportOperationRecord,
    result: OdooProdRetainedVolumeBackupImportPlan | OdooProdRetainedVolumeBackupImportResult,
    lease_owner: str,
) -> OdooProdRetainedVolumeBackupImportOperationRecord:
    finished_at = _utc_now_timestamp()
    if isinstance(result, OdooProdRetainedVolumeBackupImportPlan):
        passed = result.plan_status == "ready"
        error_message = (
            ""
            if passed
            else (
                "; ".join(result.blockers) or "Odoo retained-volume backup import plan was blocked."
            )
        )
    else:
        passed = result.import_status == "pass"
        error_message = (
            "" if passed else (result.error_message or "Odoo retained-volume backup import failed.")
        )
    return operation.model_copy(
        update={
            "status": "pass" if passed else "fail",
            "phase": "completed" if passed else "failed",
            "updated_at": finished_at,
            "finished_at": finished_at,
            "lease_owner": lease_owner,
            "result": result,
            "error_code": "",
            "error_message": error_message,
        }
    )


def _start_bootstrap_heartbeat(
    *,
    record_store: OdooStableOperationWorkerStore,
    operation_id: str,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
    stop_event: Event,
    heartbeat_lost_event: Event,
) -> Thread:
    worker = Thread(
        target=_bootstrap_heartbeat_loop,
        kwargs={
            "record_store": record_store,
            "operation_id": operation_id,
            "lease_owner": lease_owner,
            "lease_seconds": lease_seconds,
            "heartbeat_seconds": heartbeat_seconds,
            "stop_event": stop_event,
            "heartbeat_lost_event": heartbeat_lost_event,
        },
        name=f"odoo-stable-bootstrap-heartbeat-{operation_id}",
        daemon=True,
    )
    worker.start()
    return worker


def _start_target_replacement_heartbeat(
    *,
    record_store: OdooStableOperationWorkerStore,
    operation_id: str,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
    stop_event: Event,
    heartbeat_lost_event: Event,
) -> Thread:
    worker = Thread(
        target=_target_replacement_heartbeat_loop,
        kwargs={
            "record_store": record_store,
            "operation_id": operation_id,
            "lease_owner": lease_owner,
            "lease_seconds": lease_seconds,
            "heartbeat_seconds": heartbeat_seconds,
            "stop_event": stop_event,
            "heartbeat_lost_event": heartbeat_lost_event,
        },
        name=f"odoo-target-replacement-heartbeat-{operation_id}",
        daemon=True,
    )
    worker.start()
    return worker


def _start_prod_backup_restore_heartbeat(
    *,
    record_store: OdooStableOperationWorkerStore,
    operation_id: str,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
    stop_event: Event,
    heartbeat_lost_event: Event,
) -> Thread:
    worker = Thread(
        target=_prod_backup_restore_heartbeat_loop,
        kwargs={
            "record_store": record_store,
            "operation_id": operation_id,
            "lease_owner": lease_owner,
            "lease_seconds": lease_seconds,
            "heartbeat_seconds": heartbeat_seconds,
            "stop_event": stop_event,
            "heartbeat_lost_event": heartbeat_lost_event,
        },
        name=f"odoo-prod-backup-restore-heartbeat-{operation_id}",
        daemon=True,
    )
    worker.start()
    return worker


def _start_retained_volume_backup_import_heartbeat(
    *,
    record_store: OdooStableOperationWorkerStore,
    operation_id: str,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
    stop_event: Event,
    heartbeat_lost_event: Event,
) -> Thread:
    worker = Thread(
        target=_retained_volume_backup_import_heartbeat_loop,
        kwargs={
            "record_store": record_store,
            "operation_id": operation_id,
            "lease_owner": lease_owner,
            "lease_seconds": lease_seconds,
            "heartbeat_seconds": heartbeat_seconds,
            "stop_event": stop_event,
            "heartbeat_lost_event": heartbeat_lost_event,
        },
        name=f"odoo-retained-volume-backup-import-heartbeat-{operation_id}",
        daemon=True,
    )
    worker.start()
    return worker


def _bootstrap_heartbeat_loop(
    *,
    record_store: OdooStableOperationWorkerStore,
    operation_id: str,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
    stop_event: Event,
    heartbeat_lost_event: Event,
) -> None:
    while not stop_event.wait(timeout=float(heartbeat_seconds)):
        heartbeat_at = _utc_now_timestamp()
        renewed = record_store.heartbeat_odoo_stable_bootstrap_operation_record(
            operation_id=operation_id,
            lease_owner=lease_owner,
            heartbeat_at=heartbeat_at,
            lease_expires_at=_timestamp_after(heartbeat_at, seconds=lease_seconds),
        )
        if not renewed:
            heartbeat_lost_event.set()
            return


def _target_replacement_heartbeat_loop(
    *,
    record_store: OdooStableOperationWorkerStore,
    operation_id: str,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
    stop_event: Event,
    heartbeat_lost_event: Event,
) -> None:
    while not stop_event.wait(timeout=float(heartbeat_seconds)):
        heartbeat_at = _utc_now_timestamp()
        renewed = record_store.heartbeat_odoo_stable_target_replacement_operation_record(
            operation_id=operation_id,
            lease_owner=lease_owner,
            heartbeat_at=heartbeat_at,
            lease_expires_at=_timestamp_after(heartbeat_at, seconds=lease_seconds),
        )
        if not renewed:
            heartbeat_lost_event.set()
            return


def _prod_backup_restore_heartbeat_loop(
    *,
    record_store: OdooStableOperationWorkerStore,
    operation_id: str,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
    stop_event: Event,
    heartbeat_lost_event: Event,
) -> None:
    while not stop_event.wait(timeout=float(heartbeat_seconds)):
        heartbeat_at = _utc_now_timestamp()
        renewed = record_store.heartbeat_odoo_prod_backup_restore_operation_record(
            operation_id=operation_id,
            lease_owner=lease_owner,
            heartbeat_at=heartbeat_at,
            lease_expires_at=_timestamp_after(heartbeat_at, seconds=lease_seconds),
        )
        if not renewed:
            heartbeat_lost_event.set()
            return


def _retained_volume_backup_import_heartbeat_loop(
    *,
    record_store: OdooStableOperationWorkerStore,
    operation_id: str,
    lease_owner: str,
    lease_seconds: int,
    heartbeat_seconds: int,
    stop_event: Event,
    heartbeat_lost_event: Event,
) -> None:
    while not stop_event.wait(timeout=float(heartbeat_seconds)):
        heartbeat_at = _utc_now_timestamp()
        renewed = record_store.heartbeat_odoo_prod_retained_volume_backup_import_operation_record(
            operation_id=operation_id,
            lease_owner=lease_owner,
            heartbeat_at=heartbeat_at,
            lease_expires_at=_timestamp_after(heartbeat_at, seconds=lease_seconds),
        )
        if not renewed:
            heartbeat_lost_event.set()
            return


def _bootstrap_result_passed(result: OdooStableBootstrapResult) -> bool:
    return (
        result.bootstrap_status == "pass"
        and result.post_deploy_status == "pass"
        and result.health_status != "fail"
        and result.canonical_status != "fail"
        and result.logo_status != "fail"
    )


def _target_replacement_result_passed(result: OdooStableTargetReplacementApplyResult) -> bool:
    return (
        result.deploy_status == "pass"
        and result.post_deploy_status == "pass"
        and result.health_status != "fail"
        and result.canonical_status != "fail"
        and result.logo_status != "fail"
    )


def _parse_timestamp(value: str) -> datetime:
    normalized = value.strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _timestamp_after(value: str, *, seconds: int) -> str:
    return (
        (
            _parse_timestamp(value).astimezone(timezone.utc).replace(microsecond=0)
            + timedelta(seconds=seconds)
        )
        .isoformat()
        .replace("+00:00", "Z")
    )
