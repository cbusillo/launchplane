from dataclasses import dataclass
from pathlib import Path
import click

from control_plane.client_release import (
    CLIENT_RELEASE_IDEMPOTENCY_SCOPE,
    ClientReleaseStep,
    ClientReleaseStepView,
    ClientReleaseNotReady,
    _client_release_authority,
    _covering_decision,
    _prod_context,
    _require_current_release,
    _step_key,
    client_release_grant,
    client_release_grant_allows,
    client_release_step_operation_id,
    client_release_steps,
    read_client_release_step_views,
)
from control_plane.client_release_backup_continuation import (
    BackupContinuationRefused,
    BackupContinuationResult,
    BackupContinuationReview,
    _has_continuation_receipt,
    bounded_lock_waits,
    require_continuable_backup,
    resumed_backup_operation,
)
from control_plane.contracts.backup_gate_record import BackupGateRecord
from control_plane.contracts.verireel_prod_backup_gate_operation import (
    VeriReelProdBackupGateOperationRecord,
)
from control_plane.contracts.canonical_json import nonvalidating_compact_sorted_json_sha256
from control_plane.contracts.odoo_prod_promotion_operation import (
    ODOO_PROD_PROMOTION_RUN_ACTION,
    OdooProdPromotionOperationRecord,
    OdooProdPromotionRunRequest,
    odoo_prod_promotion_request_fingerprint,
    build_odoo_prod_promotion_operation_id,
)
from control_plane.contracts.odoo_stable_target_replacement import (
    OdooStableTargetReplacementRequest,
)
from control_plane.contracts.promotion_record import PromotionRecord
from control_plane.contracts.deployment_record import DeploymentRecord, deployment_record_passed
from control_plane.contracts.release_review import ReleaseReviewDecisionRecord
from control_plane.contracts.product_profile_record import LaunchplaneProductProfileRecord
from control_plane.odoo_business_hours import require_release_window
from control_plane.contracts.odoo_prod_rollback_operation import OdooProdRollbackOperationRecord
from control_plane.odoo_release_recovery import (
    odoo_release_recovery_allows,
    odoo_release_wrote_production,
    read_odoo_release_recovery,
    require_odoo_release_recovery_pin,
)
from control_plane.service_deploy_drain import admission_paused_in, read_status
from control_plane.storage.postgres import PostgresRecordStore
from control_plane.workflows.odoo_prod_backup_gate import BACKUP_GATE_SOURCE
from control_plane.workflows.odoo_prod_promotion_run import admit_odoo_prod_promotion_run
from control_plane.workflows.odoo_stable_target_replacement import (
    build_odoo_stable_target_replacement_plan,
    OdooStableTargetReplacementPlan,
)
from control_plane.workflows.production_promotion_backup import (
    ODOO_PROMOTION_BACKUP_ACTION,
    BackupCaptureNotAdmissible,
    require_production_promotion_backup,
)
from control_plane.workflows.ship import utc_now_timestamp


@dataclass(frozen=True)
class OdooContinuationObservation:
    plan: OdooStableTargetReplacementPlan
    baseline: DeploymentRecord


@dataclass(frozen=True)
class OdooContinuationEvidence:
    operation: OdooProdPromotionOperationRecord
    promotion: PromotionRecord | None
    digest: str
    observation: OdooContinuationObservation | None = None
    recapture: VeriReelProdBackupGateOperationRecord | None = None
    recapture_backup: BackupGateRecord | None = None
    recovery: OdooProdRollbackOperationRecord | None = None


def _stopped_promote_step(
    store: PostgresRecordStore,
    profile: LaunchplaneProductProfileRecord,
    decision: ReleaseReviewDecisionRecord,
    *,
    past_recovery: bool,
) -> tuple[tuple[ClientReleaseStep, ...], list[ClientReleaseStepView], int] | None:
    steps = client_release_steps(decision.release_start)
    views = [
        view
        for view in read_client_release_step_views(store=store, profile=profile, decision=decision)
        if not past_recovery or view.kind != "recovery"
    ]
    index = next((i for i, view in enumerate(views) if view.status != "pass"), len(views))
    if (
        decision.decision != "accepted"
        or profile.driver_id != "odoo"
        or index >= len(steps)
        or steps[index].kind != "promote"
        or index == 0
        or len(views) != len(steps)
        or any(view.status != "not_started" for view in views[index + 1 :])
    ):
        return None
    return steps, views, index


def require_pre_effect_original(
    store: PostgresRecordStore,
    profile: LaunchplaneProductProfileRecord,
    decision: ReleaseReviewDecisionRecord,
) -> tuple[OdooProdPromotionOperationRecord, PromotionRecord | None]:
    stopped = _stopped_promote_step(store, profile, decision, past_recovery=False)
    if stopped is None:
        raise BackupContinuationRefused("odoo_original_not_continuable")
    steps, views, index = stopped
    step = steps[index]
    operation = store.read_odoo_prod_promotion_operation_record(
        client_release_step_operation_id(profile=profile, decision=decision, step=step)
    )
    backup = store.read_verireel_prod_backup_gate_operation_record(views[index - 1].operation_id)
    expected_request = OdooProdPromotionRunRequest(
        product=profile.product,
        context=_prod_context(profile),
        request_id=f"client-release-{step.name}-{decision.record_id}",
        infrastructure_backup_record_id=backup.backup_record_id,
        expected_artifact_id=decision.checklist.candidate.artifact_id,
    )
    result = operation.result
    phases = {checkpoint.phase for checkpoint in operation.checkpoints}
    if (
        operation.status != "fail"
        or operation.phase != "failed"
        or not operation.finished_at
        or operation.cancellation is not None
        or operation.request != expected_request
        or operation.request_fingerprint
        != odoo_prod_promotion_request_fingerprint(expected_request)
        or operation.idempotency_scope != CLIENT_RELEASE_IDEMPOTENCY_SCOPE
        or operation.idempotency_key != _step_key(decision, step)
        or operation.authorization
        != client_release_grant(
            decision=decision,
            action=ODOO_PROD_PROMOTION_RUN_ACTION,
            context=operation.context,
            authorized_at=operation.authorization.authorized_at,
        )
        or not client_release_grant_allows(store, operation.authorization)
        or odoo_release_wrote_production(operation)
        or not operation.checkpoints
        or operation.checkpoints[0].phase != "created"
        or operation.checkpoints[-1].phase not in {"promotion_started", "logical_backup_started"}
        or "validated" not in phases
        or "logical_backup_started" in phases
        and operation.checkpoints[-1].phase == "promotion_started"
        and "logical_backup_completed" not in phases
        or "logical_backup_started" not in phases
        and result is not None
        and result.backup_record_id != backup.backup_record_id
    ):
        raise BackupContinuationRefused("odoo_original_effects_not_proven_absent")
    if operation.checkpoints[-1].phase == "logical_backup_started":
        _require_stopped_at_logical_backup(store, operation, decision, backup)
        require_odoo_release_recovery_pin(store, operation)
        return operation, None
    if result is None and not operation.error_code:
        require_odoo_release_recovery_pin(store, operation)
        return operation, None
    if (
        operation.error_code != "promotion_fail"
        or result is None
        or result.run_status != "fail"
        or result.input_status != "ready"
        or result.backup_status != "pass"
        or result.promotion_status != "fail"
        or result.deployment_status != "fail"
        or result.post_deploy_status != "skipped"
        or result.destination_health_status != "skipped"
        or result.deployment_record_id
        or not result.promotion_record_id
        or result.request_id != operation.request.request_id
        or result.artifact_id != decision.checklist.candidate.artifact_id
        or result.source_git_ref != decision.checklist.candidate.source_commit
        or result.infrastructure_backup_record_id != backup.backup_record_id
    ):
        raise BackupContinuationRefused("odoo_original_effects_not_proven_absent")
    promotion = store.read_promotion_record(result.promotion_record_id)
    gated_by_capture_ids_alone = result.backup_record_id == backup.backup_record_id
    logical = (
        None
        if gated_by_capture_ids_alone
        else store.read_backup_gate_record(result.backup_record_id)
    )
    evidence = promotion.backup_gate.evidence
    if (
        promotion.deploy.status != "fail"
        or promotion.deployment_record_id
        or promotion.post_deploy_update.attempted
        or promotion.post_deploy_update.status != "skipped"
        or promotion.destination_health.status != "skipped"
        or promotion.backup_gate.status != "pass"
        or not promotion.backup_gate.required
        or evidence.get("infrastructure_provider_effects_status") != "not_started"
        or (promotion.context, promotion.from_instance, promotion.to_instance)
        != (operation.context, operation.request.from_instance, operation.instance)
        or promotion.artifact_identity.artifact_id != result.artifact_id
        or promotion.backup_record_id != result.backup_record_id
        or evidence.get("infrastructure_backup_record_id") != backup.backup_record_id
        or evidence.get("infrastructure_backup_operation_id") != backup.operation_id
        or logical is not None
        and (
            logical.source != BACKUP_GATE_SOURCE
            or logical.status != "pass"
            or not logical.required
            or (logical.context, logical.instance) != (operation.context, operation.instance)
            or any(evidence.get(key) != value for key, value in logical.evidence.items())
        )
    ):
        raise BackupContinuationRefused("odoo_original_receipt_mismatch")
    require_odoo_release_recovery_pin(store, operation)
    return operation, promotion


def _written_release_promotion(
    store: PostgresRecordStore,
    profile: LaunchplaneProductProfileRecord,
    decision: ReleaseReviewDecisionRecord,
    *,
    recovering: bool = False,
) -> OdooProdPromotionOperationRecord | None:
    stopped = _stopped_promote_step(store, profile, decision, past_recovery=True)
    if stopped is None:
        return None
    steps, _views, index = stopped
    operation = store.read_odoo_prod_promotion_operation_record(
        client_release_step_operation_id(profile=profile, decision=decision, step=steps[index])
    )
    if (
        operation.status != "fail"
        or operation.phase != "failed"
        or operation.cancellation is not None
        or operation.result is None
        or not operation.result.promotion_record_id
        or not odoo_release_wrote_production(operation)
        or (
            _client_release_authority(store, operation.authorization, recovering=True) is None
            if recovering
            else not client_release_grant_allows(store, operation.authorization)
        )
    ):
        return None
    return operation


def failed_release_recovery(
    store: PostgresRecordStore,
    profile: LaunchplaneProductProfileRecord,
    decision: ReleaseReviewDecisionRecord,
) -> tuple[OdooProdPromotionOperationRecord, OdooProdRollbackOperationRecord] | None:
    operation = _written_release_promotion(store, profile, decision, recovering=True)
    recovery = read_odoo_release_recovery(store, operation) if operation is not None else None
    if (
        operation is None
        or recovery is None
        or recovery.previous_attempt is not None
        or recovery.status != "fail"
        or recovery.phase != "failed"
        or not recovery.finished_at
        or recovery.result is None
        or recovery.cancellation is not None
        or not odoo_release_recovery_allows(store, recovery)
    ):
        return None
    try:
        require_odoo_release_recovery_pin(store, operation)
    except (FileNotFoundError, KeyError, ValueError) as error:
        raise BackupContinuationRefused("odoo_recovery_target_unavailable") from error
    return operation, recovery


def failed_recovery_evidence(
    store: PostgresRecordStore,
    product: str,
    decision_record_id: str,
    review: BackupContinuationReview,
    actor: str,
) -> OdooContinuationEvidence | None:
    """A failed recovery to requeue, under recovery authority as automatic recovery runs."""
    newest = store.list_release_review_decision_records(product=product, limit=1)
    if not newest or newest[0].record_id != decision_record_id:
        return None
    covered = _covering_decision(
        store, product, decision_record_id=decision_record_id, recovering=True
    )
    if covered is None:
        return None
    profile, decision = covered
    failed = failed_release_recovery(store, profile, decision)
    if failed is None:
        return None
    written, recovery = failed
    digest = nonvalidating_compact_sorted_json_sha256(
        {
            "operation": written.model_dump(mode="json"),
            "recovery": recovery.model_dump(mode="json"),
            "profile": profile.model_dump(mode="json"),
            "decision": decision.model_dump(mode="json"),
            "actor": actor,
            "reason": review.reason,
        }
    )
    return OdooContinuationEvidence(written, None, digest, recovery=recovery)


def _recovered_deployment_id(
    store: PostgresRecordStore, operation: OdooProdPromotionOperationRecord
) -> str:
    attempt: OdooProdPromotionOperationRecord | None = operation
    while attempt is not None:
        if odoo_release_wrote_production(attempt):
            recovery = read_odoo_release_recovery(store, attempt)
            if recovery is not None and recovery.status == "pass" and recovery.result is not None:
                return recovery.result.deployment_record_id
        attempt = attempt.previous_attempt
    return ""


def require_recovered_original(
    store: PostgresRecordStore,
    profile: LaunchplaneProductProfileRecord,
    decision: ReleaseReviewDecisionRecord,
) -> tuple[OdooProdPromotionOperationRecord, PromotionRecord, OdooProdRollbackOperationRecord]:
    operation = _written_release_promotion(store, profile, decision)
    recovery = read_odoo_release_recovery(store, operation) if operation is not None else None
    if (
        operation is None
        or operation.result is None
        or recovery is None
        or recovery.status != "pass"
        or recovery.result is None
        or recovery.result.rollback_status != "pass"
        or recovery.result.artifact_id != decision.checklist.production.artifact_id
        or not recovery.result.deployment_record_id
    ):
        raise BackupContinuationRefused("odoo_original_effects_not_proven_absent")
    require_odoo_release_recovery_pin(store, operation)
    return operation, store.read_promotion_record(operation.result.promotion_record_id), recovery


def require_continuable_original(
    store: PostgresRecordStore,
    profile: LaunchplaneProductProfileRecord,
    decision: ReleaseReviewDecisionRecord,
) -> tuple[OdooProdPromotionOperationRecord, PromotionRecord | None, str]:
    """The original promotion, and when its production write was recovered, when."""
    try:
        operation, promotion = require_pre_effect_original(store, profile, decision)
    except BackupContinuationRefused as refusal:
        try:
            operation, written_promotion, recovery = require_recovered_original(
                store, profile, decision
            )
        except BackupContinuationRefused:
            raise refusal from None
        return operation, written_promotion, recovery.finished_at
    return operation, promotion, ""


def _require_stopped_at_logical_backup(
    store: PostgresRecordStore,
    operation: OdooProdPromotionOperationRecord,
    decision: ReleaseReviewDecisionRecord,
    backup: VeriReelProdBackupGateOperationRecord,
) -> None:
    result = operation.result
    if (
        operation.error_code != "promotion_fail"
        or result is None
        or result.run_status != "fail"
        or result.input_status != "ready"
        or result.backup_status != "fail"
        or (
            result.promotion_status,
            result.deployment_status,
            result.post_deploy_status,
            result.destination_health_status,
        )
        != ("skipped", "skipped", "skipped", "skipped")
        or result.deployment_record_id
        or result.promotion_record_id
        or result.request_id != operation.request.request_id
        or result.artifact_id != decision.checklist.candidate.artifact_id
        or result.source_git_ref != decision.checklist.candidate.source_commit
        or result.infrastructure_backup_record_id != backup.backup_record_id
    ):
        raise BackupContinuationRefused("odoo_original_effects_not_proven_absent")
    try:
        logical = store.read_backup_gate_record(result.backup_record_id)
    except FileNotFoundError as error:
        raise BackupContinuationRefused("odoo_original_receipt_mismatch") from error
    if (
        logical.source != BACKUP_GATE_SOURCE
        or logical.status != "fail"
        or (logical.context, logical.instance) != (operation.context, operation.instance)
    ):
        raise BackupContinuationRefused("odoo_original_receipt_mismatch")


def continuation_left_capture_unused(store: object, promotion: PromotionRecord) -> bool:
    if (
        not isinstance(store, PostgresRecordStore)
        or promotion.deploy.status != "fail"
        or promotion.deployment_record_id
        or promotion.backup_gate.evidence.get("infrastructure_provider_effects_status")
        != "not_started"
    ):
        return False
    product = promotion.backup_gate.evidence.get("infrastructure_product", "")
    if not product:
        return False
    for current in store.list_odoo_prod_promotion_operation_records(
        product=product,
        context_name=promotion.context,
        instance_name=promotion.to_instance,
    ):
        while True:
            original = current.previous_attempt
            if original is None:
                break
            archived = current.previous_promotion
            if archived == promotion and original.result is not None:
                try:
                    decision = store.read_release_review_decision_record(
                        product=product,
                        record_id=original.authorization.release_decision_record_id,
                    )
                except FileNotFoundError:
                    return False
                return (
                    original.status == "fail"
                    and original.phase == "failed"
                    and original.error_code == "promotion_fail"
                    and original.authorization.grant == "client_release_acceptance"
                    and decision.decision == "accepted"
                    and decision.product == original.product == product
                    and (original.context, original.instance) == (promotion.context, "prod")
                    and original.authorization
                    == client_release_grant(
                        decision=decision,
                        action=ODOO_PROD_PROMOTION_RUN_ACTION,
                        context=original.context,
                        authorized_at=original.authorization.authorized_at,
                    )
                    and original.idempotency_scope == CLIENT_RELEASE_IDEMPOTENCY_SCOPE
                    and original.idempotency_key
                    in {
                        _step_key(decision, step)
                        for step in client_release_steps(decision.release_start)
                        if step.kind == "promote"
                    }
                    and original.operation_id
                    == build_odoo_prod_promotion_operation_id(
                        product=original.product,
                        context=original.context,
                        idempotency_key=original.idempotency_key,
                        idempotency_scope=original.idempotency_scope,
                    )
                    and original.request_fingerprint
                    == odoo_prod_promotion_request_fingerprint(original.request)
                    and original.result.promotion_record_id == promotion.record_id
                    and original.result.backup_record_id == promotion.backup_record_id
                    and original.request.infrastructure_backup_record_id
                    == promotion.backup_gate.evidence.get("infrastructure_backup_record_id")
                    and original.request.expected_artifact_id
                    == promotion.artifact_identity.artifact_id
                    and not original.result.deployment_record_id
                    and original.result.post_deploy_status == "skipped"
                    and original.result.destination_health_status == "skipped"
                    and not odoo_release_wrote_production(original)
                )
            current = original
    return False


def qualify_odoo_continuation(
    store: PostgresRecordStore,
    root: Path,
    product: str,
    decision_record_id: str,
    review: BackupContinuationReview,
    actor: str,
    *,
    observed: OdooContinuationObservation | None = None,
    session: object | None = None,
) -> OdooContinuationEvidence:
    if (
        admission_paused_in(store, session)
        if session is not None
        else read_status(store).get("admission_paused")
    ):
        raise BackupContinuationRefused("service_deploy_draining")
    if recovery_evidence := failed_recovery_evidence(
        store, product, decision_record_id, review, actor
    ):
        return recovery_evidence
    covered = _covering_decision(store, product, decision_record_id=decision_record_id)
    if covered is None:
        raise BackupContinuationRefused("release_acceptance_no_longer_current")
    profile, decision = covered
    if observed is None:
        _require_current_release(store, root, profile, decision)
        require_release_window(
            store=store, profile=profile, decision=decision, control_plane_root=root
        )
    operation, promotion, recovered_at = require_continuable_original(store, profile, decision)
    promotion_record_id = promotion.record_id if promotion is not None else ""
    try:
        backup = require_production_promotion_backup(
            record_store=store,
            product=product,
            context=operation.context,
            instance="prod",
            promotion_action=ODOO_PROMOTION_BACKUP_ACTION,
            backup_record_id=operation.request.infrastructure_backup_record_id,
            active_promotion_record_id=promotion_record_id,
        )
    except BackupCaptureNotAdmissible as error:
        if error.reason not in {"expired", "superseded"}:
            raise
        return _recapture_evidence(store, profile, decision, operation, promotion, review, actor)
    if recovered_at and backup.evidence.get("independent_backup_finished_at", "") <= recovered_at:
        return _recapture_evidence(store, profile, decision, operation, promotion, review, actor)
    if observed is None:
        admission = admit_odoo_prod_promotion_run(
            control_plane_root=root,
            record_store=store,
            request=operation.request,
            release_decision=decision,
            active_promotion_record_id=promotion_record_id,
        )
        if (
            admission.blocked_reason
            or admission.inputs_result.artifact_id != operation.request.expected_artifact_id
        ):
            raise ClientReleaseNotReady("promotion_not_ready")
        observed = OdooContinuationObservation(
            *qualified_current_odoo_target(store, root, operation, decision)
        )
    plan, baseline = observed.plan, observed.baseline
    digest = nonvalidating_compact_sorted_json_sha256(
        {
            "operation": operation.model_dump(mode="json"),
            "promotion": promotion.model_dump(mode="json") if promotion is not None else None,
            "profile": profile.model_dump(mode="json"),
            "decision": decision.model_dump(mode="json"),
            "baseline": baseline.model_dump(mode="json"),
            "plan": plan.model_dump(mode="json"),
            "backup": {
                key: value
                for key, value in backup.evidence.items()
                if key != "admission_checked_at"
            },
            "actor": actor,
            "reason": review.reason,
        }
    )
    return OdooContinuationEvidence(operation, promotion, digest, observed)


def _recapture_evidence(
    store: PostgresRecordStore,
    profile: LaunchplaneProductProfileRecord,
    decision: ReleaseReviewDecisionRecord,
    operation: OdooProdPromotionOperationRecord,
    promotion: PromotionRecord | None,
    review: BackupContinuationReview,
    actor: str,
) -> OdooContinuationEvidence:
    steps = client_release_steps(decision.release_start)
    index = next(
        index
        for index, step in enumerate(steps)
        if client_release_step_operation_id(profile=profile, decision=decision, step=step)
        == operation.operation_id
    )
    backup_operation = store.read_verireel_prod_backup_gate_operation_record(
        client_release_step_operation_id(profile=profile, decision=decision, step=steps[index - 1])
    )
    backup = store.read_backup_gate_record(backup_operation.backup_record_id)
    require_continuable_backup(store, backup_operation, backup)
    digest = nonvalidating_compact_sorted_json_sha256(
        {
            "operation": operation.model_dump(mode="json"),
            "promotion": promotion.model_dump(mode="json") if promotion is not None else None,
            "profile": profile.model_dump(mode="json"),
            "decision": decision.model_dump(mode="json"),
            "recapture": backup_operation.model_dump(mode="json"),
            "recapture_backup": backup.model_dump(mode="json"),
            "actor": actor,
            "reason": review.reason,
        }
    )
    return OdooContinuationEvidence(
        operation, promotion, digest, recapture=backup_operation, recapture_backup=backup
    )


def qualified_current_odoo_target(
    store: PostgresRecordStore,
    root: Path,
    operation: OdooProdPromotionOperationRecord,
    decision: ReleaseReviewDecisionRecord,
) -> tuple[OdooStableTargetReplacementPlan, DeploymentRecord]:
    plan = build_odoo_stable_target_replacement_plan(
        control_plane_root=root,
        record_store=store,
        request=OdooStableTargetReplacementRequest(
            product=operation.product,
            instance="prod",
            artifact_id=decision.checklist.candidate.artifact_id,
            source_git_ref=decision.checklist.candidate.source_commit,
            allow_empty_data=True,
            expected_current_artifact_id=decision.checklist.production.artifact_id,
        ),
    )
    target = plan.current_target
    baseline = store.read_deployment_record(
        operation.checkpoints[0].evidence["recovery_deployment_record_id"]
    )
    recovered = _recovered_deployment_id(store, operation)
    if (
        target is not None
        and recovered
        and target.runtime_identity_deployment_record_id == recovered
    ):
        restored = store.read_deployment_record(recovered)
        original_target, restored_target = baseline.deployed_target, restored.deployed_target
        if (
            not deployment_record_passed(restored)
            or restored.artifact_identity is None
            or baseline.artifact_identity is None
            or restored.artifact_identity.artifact_id != baseline.artifact_identity.artifact_id
            or (restored.context, restored.instance) != (baseline.context, baseline.instance)
            or original_target is None
            or restored_target is None
            or (
                restored_target.provider_id,
                restored_target.target_id,
                restored_target.provider_target_type,
            )
            != (
                original_target.provider_id,
                original_target.target_id,
                original_target.provider_target_type,
            )
        ):
            raise BackupContinuationRefused("odoo_current_target_or_plan_changed")
        baseline = restored
    deployed = baseline.deployed_target
    if (
        plan.plan_status != "ready"
        or plan.strategy != "recreate-in-place"
        or (plan.product, plan.context, plan.instance)
        != (operation.product, operation.context, "prod")
        or plan.expected_artifact_id != operation.request.expected_artifact_id
        or plan.expected_source_git_ref != decision.checklist.candidate.source_commit
        or target is None
        or deployed is None
        or deployed.provider_id != "dokploy"
        or (target.target_id, target.target_type)
        != (deployed.target_id, deployed.provider_target_type)
        or not target.runtime_identity_present
        or target.runtime_identity_deployment_record_id != baseline.record_id
    ):
        raise BackupContinuationRefused("odoo_current_target_or_plan_changed")
    return plan, baseline


def require_continued_odoo_target(
    store: PostgresRecordStore,
    root: Path,
    operation: OdooProdPromotionOperationRecord,
) -> None:
    if operation.previous_attempt is None or odoo_release_wrote_production(operation):
        return
    try:
        decision = store.read_release_review_decision_record(
            product=operation.product,
            record_id=operation.authorization.release_decision_record_id,
        )
        profile = store.read_product_profile_record(operation.product)
        _require_current_release(store, root, profile, decision)
        qualified_current_odoo_target(store, root, operation, decision)
    except (ClientReleaseNotReady, FileNotFoundError, KeyError, ValueError) as error:
        raise click.ClickException(
            "Continued Odoo release no longer matches its accepted target."
        ) from error


def continue_release_odoo_promotion(
    *,
    store: PostgresRecordStore,
    root: Path,
    product: str,
    decision_record_id: str,
    review: BackupContinuationReview,
    actor: str,
    trace_id: str,
) -> BackupContinuationResult:
    receipts: list[
        OdooProdPromotionOperationRecord
        | VeriReelProdBackupGateOperationRecord
        | OdooProdRollbackOperationRecord
    ] = []
    if review.apply:
        receipts.extend(store.list_odoo_prod_promotion_operation_records(product=product))
        receipts.extend(_release_backup_operations(store, product, decision_record_id))
        receipts.extend(store.list_odoo_prod_rollback_operation_records(product=product))
    for operation in receipts:
        authorization = operation.authorization
        if (
            authorization is not None
            and authorization.release_decision_record_id == decision_record_id
            and _has_continuation_receipt(operation, review, actor)
        ):
            return BackupContinuationResult(
                trace_id=trace_id,
                decision_record_id=decision_record_id,
                operation_id=operation.operation_id,
                review_digest=review.expected_digest,
                status="replayed",
            )
    evidence = qualify_odoo_continuation(store, root, product, decision_record_id, review, actor)
    operation_id = (evidence.recapture or evidence.recovery or evidence.operation).operation_id
    if review.apply:
        if review.expected_digest != evidence.digest:
            raise BackupContinuationRefused("backup_continuation_review_changed")
        if evidence.recapture is not None and evidence.recapture_backup is not None:
            resumed = resumed_backup_operation(
                evidence.recapture,
                evidence.recapture_backup,
                evidence.digest,
                review,
                actor,
                trace_id,
            )
            expected, expected_backup = evidence.recapture, evidence.recapture_backup
            continued = bounded_lock_waits(
                store,
                lambda: store.continue_precapture_backup_operation(
                    expected=expected,
                    resumed=resumed,
                    expected_backup=expected_backup,
                    expected_native_context={},
                ),
            )
            current_receipt: (
                OdooProdPromotionOperationRecord
                | VeriReelProdBackupGateOperationRecord
                | OdooProdRollbackOperationRecord
            ) = store.read_verireel_prod_backup_gate_operation_record(operation_id)
        elif evidence.recovery is not None:
            failed_recovery = evidence.recovery
            resumed_recovery = _resumed_recovery(failed_recovery, evidence.digest, review, actor)
            continued = bounded_lock_waits(
                store,
                lambda: store.continue_failed_odoo_recovery_operation(
                    expected=failed_recovery,
                    resumed=resumed_recovery,
                    review=review,
                    actor=actor,
                ),
            )
            current_receipt = store.read_odoo_prod_rollback_operation_record(operation_id)
        else:
            continued = _continue_promotion(store, root, evidence, review, actor)
            current_receipt = store.read_odoo_prod_promotion_operation_record(operation_id)
        if not continued:
            if not _has_continuation_receipt(current_receipt, review, actor):
                raise BackupContinuationRefused("backup_continuation_review_changed")
            return BackupContinuationResult(
                trace_id=trace_id,
                decision_record_id=decision_record_id,
                operation_id=operation_id,
                review_digest=evidence.digest,
                status="replayed",
            )
    return BackupContinuationResult(
        trace_id=trace_id,
        decision_record_id=decision_record_id,
        operation_id=operation_id,
        review_digest=evidence.digest,
        status="queued" if review.apply else "ready",
    )


def _release_backup_operations(
    store: PostgresRecordStore, product: str, decision_record_id: str
) -> list[VeriReelProdBackupGateOperationRecord]:
    try:
        decision = store.read_release_review_decision_record(
            product=product, record_id=decision_record_id
        )
        profile = store.read_product_profile_record(product)
    except FileNotFoundError:
        return []
    operations = []
    for step in client_release_steps(decision.release_start):
        if step.kind != "backup":
            continue
        try:
            operations.append(
                store.read_verireel_prod_backup_gate_operation_record(
                    client_release_step_operation_id(profile=profile, decision=decision, step=step)
                )
            )
        except FileNotFoundError:
            continue
    return operations


def _resumed_recovery(
    recovery: OdooProdRollbackOperationRecord,
    digest: str,
    review: BackupContinuationReview,
    actor: str,
) -> OdooProdRollbackOperationRecord:
    now = utc_now_timestamp()
    resumed = recovery.model_copy(
        update={
            "previous_attempt": recovery,
            "continuation_digest": digest,
            "continuation_actor": actor,
            "continuation_reason": review.reason,
            "continued_at": now,
            "status": "pending",
            "phase": "created",
            "updated_at": now,
            "started_at": "",
            "finished_at": "",
            "lease_owner": "",
            "lease_expires_at": "",
            "heartbeat_at": "",
            "result": None,
            "error_code": "",
            "error_message": "",
            "attempt": 0,
            "checkpoints": (recovery.checkpoints[0],),
        }
    )
    return OdooProdRollbackOperationRecord.model_validate(resumed.model_dump(mode="json"))


def _continue_promotion(
    store: PostgresRecordStore,
    root: Path,
    evidence: OdooContinuationEvidence,
    review: BackupContinuationReview,
    actor: str,
) -> bool:
    now = utc_now_timestamp()
    operation = evidence.operation
    resumed = operation.model_copy(
        update={
            "previous_attempt": operation,
            "previous_promotion": evidence.promotion,
            "continuation_digest": evidence.digest,
            "continuation_actor": actor,
            "continuation_reason": review.reason,
            "continued_at": now,
            "status": "pending",
            "phase": "created",
            "updated_at": now,
            "started_at": "",
            "finished_at": "",
            "lease_owner": "",
            "lease_expires_at": "",
            "heartbeat_at": "",
            "result": None,
            "error_code": "",
            "error_message": "",
            "attempt": 0,
            "checkpoints": (operation.checkpoints[0],),
        }
    )
    validated = OdooProdPromotionOperationRecord.model_validate(resumed.model_dump(mode="json"))
    return bounded_lock_waits(
        store,
        lambda: store.continue_pre_effect_odoo_promotion_operation(
            expected=operation,
            resumed=validated,
            root=root,
            review=review,
            actor=actor,
            observed=evidence.observation,
        ),
    )


def resume_recaptured_odoo_promotion(
    store: PostgresRecordStore,
    root: Path,
    profile: LaunchplaneProductProfileRecord,
    decision: ReleaseReviewDecisionRecord,
    backup_operation: object,
) -> str:
    if (
        not isinstance(backup_operation, VeriReelProdBackupGateOperationRecord)
        or backup_operation.previous_attempt is None
        or not backup_operation.continuation_digest
        or backup_operation.status != "pass"
    ):
        return ""
    try:
        original, _promotion, _recovered_at = require_continuable_original(store, profile, decision)
    except BackupContinuationRefused:
        return ""
    archived = backup_operation.previous_attempt
    if (
        not original.finished_at
        or not archived.finished_at
        or archived.finished_at > original.finished_at
        or original.continued_at >= backup_operation.continued_at
    ):
        return ""
    review = BackupContinuationReview(reason=backup_operation.continuation_reason)
    actor = backup_operation.continuation_actor
    try:
        evidence = qualify_odoo_continuation(
            store, root, profile.product, decision.record_id, review, actor
        )
        if evidence.recapture is not None or evidence.operation != original:
            return ""
        applied = review.model_copy(update={"apply": True, "expected_digest": evidence.digest})
        if not _continue_promotion(store, root, evidence, applied, actor):
            return ""
    except BackupContinuationRefused as error:
        raise ClientReleaseNotReady(error.code) from error
    return original.operation_id
