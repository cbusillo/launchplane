from __future__ import annotations

from control_plane.contracts.release_review import ReleaseReviewDecisionRecord

from collections.abc import Callable
from pathlib import Path
from control_plane.release_review import accepted_release_source, require_release_approval
from typing import Literal, Protocol

import click
from pydantic import BaseModel, ConfigDict, Field, model_validator

from control_plane import release_tuples as control_plane_release_tuples
from control_plane.contracts.artifact_identity import ArtifactIdentityManifest
from control_plane.contracts.backup_gate_record import BackupGateRecord
from control_plane.contracts.deployment_record import DeploymentRecord
from control_plane.contracts.environment_inventory import EnvironmentInventory
from control_plane.contracts.odoo_cutover import OdooCutoverPlan, ODOO_CUTOVER_TERMINAL_STEPS
from control_plane.odoo_cutover_storage import DeploymentStore
from control_plane.odoo_cutover_plan import resolve_profile_cutover_plan, persisted_cutover
from control_plane.workflows.odoo_cutover import OdooCutoverProvider
from control_plane.workflows.odoo_cutover_deployment import (
    OdooCutoverApplyResult,
    execute_odoo_cutover_deployment,
)
from control_plane.contracts.promotion_record import (
    ArtifactIdentityReference,
    BackupGateEvidence,
    DeploymentEvidence,
    HealthcheckEvidence,
    PostDeployUpdateEvidence,
    PromotionRecord,
)
from control_plane.contracts.release_tuple_record import ReleaseTupleRecord
from control_plane.contracts.odoo_stable_target_replacement import (
    OdooStableTargetReplacementApplyRequest,
    OdooStableTargetReplacementApplyResult,
)
from control_plane.workflows.odoo_stable_target_replacement import (
    OdooStableTargetReplacementStore,
    execute_odoo_stable_target_replacement_apply,
    TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE,
)
from control_plane.workflows.odoo_prod_backup_gate import BACKUP_GATE_SOURCE
from control_plane.workflows.ship import utc_now_timestamp
from control_plane.workflows.inventory import build_environment_inventory
from control_plane.workflows.production_promotion_backup import (
    ODOO_PROMOTION_BACKUP_ACTION,
    ProductionPromotionBackupGuard,
    production_promotion_backup_guard,
    require_production_promotion_backup,
)


class OdooProdPromotionStore(OdooStableTargetReplacementStore, DeploymentStore, Protocol):
    def read_artifact_manifest(self, artifact_id: str) -> ArtifactIdentityManifest: ...
    def list_deployment_records(
        self, *, context_name: str = "", instance_name: str = "", limit: int | None = None
    ) -> tuple[DeploymentRecord, ...]: ...

    def read_backup_gate_record(self, record_id: str) -> BackupGateRecord: ...

    def read_deployment_record(self, record_id: str) -> DeploymentRecord: ...

    def read_release_tuple_record(
        self, *, context_name: str, channel_name: str
    ) -> ReleaseTupleRecord: ...

    def write_environment_inventory(self, record: EnvironmentInventory) -> object: ...

    def write_promotion_record(self, record: PromotionRecord) -> object: ...
    def read_promotion_record(self, record_id: str) -> PromotionRecord: ...

    def write_release_tuple_record(self, record: ReleaseTupleRecord) -> object: ...


class OdooProdPromotionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(default=1, ge=1)
    context: str
    from_instance: str = "testing"
    to_instance: str = "prod"
    product: str = ""
    artifact_id: str
    backup_record_id: str
    infrastructure_backup_record_id: str = ""
    source_git_ref: str = ""
    wait: bool = True
    timeout_seconds: int | None = Field(default=None, ge=1)
    verify_health: bool = True
    health_timeout_seconds: int | None = Field(default=None, ge=1)
    no_cache: bool = False

    @model_validator(mode="after")
    def _validate_request(self) -> "OdooProdPromotionRequest":
        self.context = self.context.strip().lower()
        self.from_instance = self.from_instance.strip().lower()
        self.to_instance = self.to_instance.strip().lower()
        self.product = self.product.strip()
        self.artifact_id = self.artifact_id.strip()
        self.backup_record_id = self.backup_record_id.strip()
        self.infrastructure_backup_record_id = self.infrastructure_backup_record_id.strip()
        self.source_git_ref = self.source_git_ref.strip()
        if not self.context:
            raise ValueError("Odoo prod promotion requires context.")
        if self.from_instance != "testing" or self.to_instance != "prod":
            raise ValueError("Odoo prod promotion requires testing -> prod.")
        if not self.artifact_id:
            raise ValueError("Odoo prod promotion requires artifact_id.")
        if not self.backup_record_id:
            raise ValueError("Odoo prod promotion requires backup_record_id.")
        if not self.wait:
            raise ValueError(
                "Odoo prod promotion requires wait=true so Launchplane can verify the stable lane."
            )
        if self.verify_health and not self.wait:
            raise ValueError("Odoo prod promotion health verification requires wait=true.")
        return self


class OdooProdPromotionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    context: str
    from_instance: str
    to_instance: str
    artifact_id: str
    backup_record_id: str
    infrastructure_backup_record_id: str = ""
    promotion_record_id: str = ""
    deployment_record_id: str = ""
    release_tuple_id: str = ""
    promotion_status: Literal["pass", "fail"]
    deployment_status: Literal["pending", "pass", "fail", "skipped"] = "skipped"
    post_deploy_status: Literal["pending", "pass", "fail", "skipped"] = "skipped"
    destination_health_status: Literal["pending", "pass", "fail", "skipped"] = "skipped"
    error_message: str = ""


def infrastructure_capture_is_release_backup(
    decision: ReleaseReviewDecisionRecord | None,
    *,
    cutover: bool,
    infrastructure_backup_record_id: str,
) -> bool:
    """Whether a release's snapshot plus PBS capture is its whole backup.

    Two-slot and first releases keep their logical backup, which carries data.
    """
    from control_plane.contracts.release_review import AbsentProduction

    return (
        decision is not None
        and decision.decision == "accepted"
        and not isinstance(decision.checklist.production, AbsentProduction)
        and not cutover
        and bool(infrastructure_backup_record_id)
    )


def execute_odoo_prod_promotion(
    *,
    control_plane_root: Path,
    state_dir: Path,
    database_url: str | None,
    record_store: OdooProdPromotionStore,
    request: OdooProdPromotionRequest,
    provider_effect_checkpoint: Callable[[str], None] | None = None,
    hold_uncertain_effects: bool = False,
    cutover_provider: OdooCutoverProvider | None = None,
    cutover_plan: OdooCutoverPlan | None = None,
    cutover_provider_factory: Callable[[OdooCutoverPlan], OdooCutoverProvider] | None = None,
    release_decision: ReleaseReviewDecisionRecord | None = None,
    cutover_dispatch_guard: Callable[[], None] | None = None,
    operation_id: str = "",
    operation_lease_owner: str = "",
) -> OdooProdPromotionResult:
    del state_dir, database_url
    product = _resolve_product_profile_key(product=request.product, context=request.context)
    recovery = persisted_cutover(record_store, cutover_plan)
    accepted_source = None
    if recovery is None and release_decision is not None:
        accepted_source = accepted_release_source(
            record_store=record_store,
            profile=record_store.read_product_profile_record(product),
            decision=release_decision,
        )
    elif recovery is None:
        release_decision = require_release_approval(
            control_plane_root=control_plane_root,
            record_store=record_store,
            product=product,
            artifact_id=request.artifact_id,
            source_commit=request.source_git_ref,
        )
    if release_decision is not None and (
        release_decision.product != product
        or release_decision.checklist.candidate.artifact_id != request.artifact_id
        or accepted_source is not None
        and release_decision.checklist.candidate.source_commit != request.source_git_ref
    ):
        raise click.ClickException("Release decision differs from the promotion product/artifact.")
    promotion_record_id = _promotion_record_id(
        context=request.context,
        from_instance=request.from_instance,
        to_instance=request.to_instance,
    )
    backup_gate = None
    infrastructure_backup = None
    backup_checkpoint = None
    try:
        if cutover_plan is None:
            try:
                cutover_plan = resolve_profile_cutover_plan(
                    record_store,
                    product=product,
                    context=request.context,
                    instance=request.to_instance,
                    artifact_id=request.artifact_id,
                    release_id=request.backup_record_id,
                )
            except FileNotFoundError:
                # Existing approval/backup gates retain their original order for
                # legacy records. Replacement still requires the real profile.
                cutover_plan = None
        if cutover_plan is not None:
            from control_plane.odoo_cutover_plan import decision_bound_cutover_plan

            try:
                admitted = persisted_cutover(record_store, cutover_plan)
                cutover_plan = decision_bound_cutover_plan(
                    cutover_plan, release_decision, stored=admitted is not None
                )
                # Preserve a completed/uncertain attempt's audit even when a
                # newly unavailable host capability refuses the replay.
                recovery = persisted_cutover(record_store, cutover_plan)
                if cutover_provider is None and cutover_provider_factory is not None:
                    cutover_provider = cutover_provider_factory(cutover_plan)
                if cutover_provider is None:
                    raise ValueError("Two-slot provider/runtime binding is unavailable.")
                cutover_provider.preflight(cutover_plan)
            except ValueError as error:
                raise click.ClickException(str(error)) from error
        if cutover_plan is not None:
            from control_plane.odoo_cutover_plan import cutover_record_id

            promotion_record_id = "promotion-cutover-" + cutover_record_id(cutover_plan)
        infrastructure_backup = require_production_promotion_backup(
            record_store=record_store,
            product=product,
            context=request.context,
            instance=request.to_instance,
            promotion_action=ODOO_PROMOTION_BACKUP_ACTION,
            backup_record_id=request.infrastructure_backup_record_id,
            cutover_recovery=recovery,
        )
        artifact_manifest = record_store.read_artifact_manifest(request.artifact_id)
        source_tuple = _read_source_tuple(
            record_store=record_store,
            request=request,
            admitted_plan=recovery.plan if recovery is not None else None,
            accepted_source=accepted_source,
        )
        if any(
            item.odoo_cutover is not None
            and item.odoo_cutover.step not in ODOO_CUTOVER_TERMINAL_STEPS
            and (cutover_plan is None or item.odoo_cutover.plan != cutover_plan)
            for item in record_store.list_deployment_records(
                context_name=request.context, instance_name=request.to_instance
            )
        ):
            raise click.ClickException(
                "Unfinished cutover requires its persisted plan/provider or coherent recovery; in-place promotion is refused."
            )
        backup_gate = record_store.read_backup_gate_record(request.backup_record_id)
        from control_plane.odoo_first_release import FIRST_RELEASE_ABSENCE_SOURCE
        from control_plane.contracts.release_review import AbsentProduction

        absence_gate = (
            release_decision is not None
            and isinstance(release_decision.checklist.production, AbsentProduction)
            and backup_gate.source == FIRST_RELEASE_ABSENCE_SOURCE
            and backup_gate.evidence.get("release_decision_record_id") == release_decision.record_id
            and backup_gate.evidence.get("operation_id") == operation_id
            and backup_gate.evidence.get("authority_sha256")
            == release_decision.checklist.production.authority_sha256
        )
        # A Client-accepted in-place release names its verified infrastructure
        # capture, checked above, as its backup gate instead of a logical backup.
        infrastructure_gate = (
            infrastructure_capture_is_release_backup(
                release_decision,
                cutover=cutover_plan is not None,
                infrastructure_backup_record_id=request.infrastructure_backup_record_id,
            )
            and request.backup_record_id == request.infrastructure_backup_record_id
        )
        if (
            backup_gate.source != BACKUP_GATE_SOURCE
            and not absence_gate
            and not infrastructure_gate
            or not backup_gate.required
            or backup_gate.status != "pass"
            or backup_gate.context != request.context
            or backup_gate.instance != request.to_instance
        ):
            raise click.ClickException(
                "Odoo prod promotion requires the exact passing ordinary production backup gate."
            )
        pending_record = _build_promotion_record(
            record_id=promotion_record_id,
            request=request,
            deployment_record=None,
            deployment_status="pending",
            backup_gate=backup_gate,
            infrastructure_backup=infrastructure_backup,
        )
        with production_promotion_backup_guard(
            record_store=record_store,
            product=product,
            context=request.context,
            instance=request.to_instance,
            promotion_action=ODOO_PROMOTION_BACKUP_ACTION,
            backup_record_id=request.infrastructure_backup_record_id,
            pending_promotion=pending_record,
            cutover_recovery=recovery,
        ) as backup_checkpoint:
            replacement_result: OdooCutoverApplyResult | OdooStableTargetReplacementApplyResult
            if cutover_plan is not None:
                plan = cutover_plan
                if cutover_provider is None:
                    raise click.ClickException(
                        "Two-slot provider/runtime binding is unavailable; refusing in-place fallback."
                    )
                production_tuple = record_store.read_release_tuple_record(
                    context_name=request.context, channel_name=request.to_instance
                )
                if (
                    plan.candidate != artifact_manifest
                    or plan.production
                    != record_store.read_artifact_manifest(production_tuple.artifact_id)
                    and production_tuple.artifact_id != plan.candidate.artifact_id
                    or plan.new.binding.product_id != product
                    or plan.new.binding.environment_id != request.to_instance
                ):
                    raise click.ClickException(
                        "Two-slot plan does not match current production/accepted candidate authority."
                    )
                # Preserve the existing worker authorization/recovery-pin boundary
                # before the private provider begins any release effects.
                cutover_checkpoint = _checkpoint_chain(
                    provider_effect_checkpoint, backup_checkpoint
                )
                cutover_checkpoint(TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE)
                replacement_result = execute_odoo_cutover_deployment(
                    plan=plan,
                    record_store=record_store,
                    provider=cutover_provider,
                    context=request.context,
                    instance=request.to_instance,
                    checkpoint=cutover_checkpoint,
                    dispatch_guard=cutover_dispatch_guard,
                )
            else:
                from control_plane.contracts.release_review import AbsentProduction
                from control_plane.odoo_first_release import first_release_has_retained_stack

                first_release = release_decision is not None and isinstance(
                    release_decision.checklist.production, AbsentProduction
                )
                initial_empty = (
                    first_release
                    and release_decision is not None
                    and not first_release_has_retained_stack(
                        record_store, request.context, product=release_decision.product
                    )
                )
                replacement_result = execute_odoo_stable_target_replacement_apply(
                    control_plane_root=control_plane_root,
                    record_store=record_store,
                    request=OdooStableTargetReplacementApplyRequest(
                        product=product,
                        instance=request.to_instance,
                        artifact_id=request.artifact_id,
                        source_git_ref=request.source_git_ref or artifact_manifest.source_commit,
                        allow_empty_data=True,
                        verify_health=request.verify_health,
                        verify_canonical=request.verify_health,
                        verify_logo=request.verify_health,
                        timeout_seconds=request.timeout_seconds,
                        health_timeout_seconds=request.health_timeout_seconds,
                        no_cache=request.no_cache,
                        data_source_mode="empty" if initial_empty else "existing",
                    ),
                    release_website_settings=release_decision.checklist.website_settings
                    if release_decision is not None
                    else None,
                    release_operation=True,
                    hold_uncertain_effects=hold_uncertain_effects,
                    provider_effect_checkpoint=_checkpoint_chain(
                        provider_effect_checkpoint, backup_checkpoint
                    ),
                    operation_id=operation_id,
                    operation_lease_owner=operation_lease_owner,
                    release_decision=release_decision if first_release else None,
                )
        infrastructure_backup.evidence.update(backup_checkpoint.evidence)
        deployment_record = _read_deployment_record_if_present(
            record_store=record_store,
            deployment_record_id=replacement_result.deployment_record_id,
        )
        deploy_status: Literal["pass", "fail"] = replacement_result.deploy_status
        final_record = _build_promotion_record(
            record_id=promotion_record_id,
            request=request,
            deployment_record=deployment_record,
            deployment_status=deploy_status,
            backup_gate=backup_gate,
            infrastructure_backup=infrastructure_backup,
            post_deploy_status=replacement_result.post_deploy_status,
            destination_health_status=replacement_result.health_status,
        )
        release_tuple_id = _persist_promotion_result(
            record_store,
            final_record,
            deployment_record,
            source_tuple,
            (cutover_dispatch_guard if cutover_plan is not None else None) or (lambda: None),
        )
        return _result_from_record(
            record=final_record,
            release_tuple_id=release_tuple_id,
            error_message=replacement_result.error_message,
        )
    except click.ClickException as error:
        if recovery is not None and recovery.step in ODOO_CUTOVER_TERMINAL_STEPS:
            # A stable release key owns its completed audit record. A refused
            # replay must not replace that history with a new failure record.
            raise
        if recovery is not None and recovery.step not in ODOO_CUTOVER_TERMINAL_STEPS:
            raise RuntimeError("Cutover remains unfinished; retain its recovery hold.") from error
        from control_plane.lane_movement import LaneMovementRefused

        if isinstance(error, LaneMovementRefused) and error.code == "source_order_unavailable":
            raise
        if infrastructure_backup is not None and backup_checkpoint is not None:
            infrastructure_backup.evidence.update(backup_checkpoint.evidence)
        failed_record = _build_promotion_record(
            record_id=promotion_record_id,
            request=request,
            deployment_record=None,
            deployment_status="fail",
            backup_gate=backup_gate,
            infrastructure_backup=infrastructure_backup,
        )
        record_store.write_promotion_record(failed_record)
        return _result_from_record(
            record=failed_record,
            release_tuple_id="",
            error_message=str(error),
        )


def _persist_promotion_result(
    store: OdooProdPromotionStore,
    record: PromotionRecord,
    deployment: DeploymentRecord | None,
    source_tuple: ReleaseTupleRecord | None,
    guard: Callable[[], None],
) -> str:
    guard()
    store.write_promotion_record(record)
    if record.deploy.status != "pass" or deployment is None:
        return ""
    guard()
    store.write_environment_inventory(
        build_environment_inventory(
            deployment_record=deployment,
            updated_at=utc_now_timestamp(),
            promotion_record_id=record.record_id,
            promoted_from_instance=record.from_instance,
        )
    )
    guard()
    return _write_promoted_release_tuple(
        record_store=store,
        source_tuple=source_tuple,
        deployment_record=deployment,
        promotion_record=record,
    )


def complete_odoo_cutover_promotion_audit(
    *,
    store: OdooProdPromotionStore,
    plan: OdooCutoverPlan,
    provider: OdooCutoverProvider,
    dispatch_guard: Callable[[], None],
) -> OdooProdPromotionResult:
    from control_plane.odoo_cutover_plan import cutover_record_id

    record = persisted_cutover(store, plan)
    promotion = store.read_promotion_record("promotion-cutover-" + cutover_record_id(plan))
    if (
        record is None
        or record.step != "complete"
        or (promotion.context, promotion.to_instance, promotion.artifact_identity.artifact_id)
        != (
            plan.new.runtime_identity.context,
            plan.new.binding.environment_id,
            plan.candidate.artifact_id,
        )
        or promotion.backup_gate.status != "pass"
    ):
        raise ValueError("completion audit lacks its original verified cutover and promotion")
    execute_odoo_cutover_deployment(
        plan=plan,
        record_store=store,
        provider=provider,
        context=promotion.context,
        instance=promotion.to_instance,
        checkpoint=lambda _step: None,
        dispatch_guard=dispatch_guard,
    )
    dispatch_guard()
    deployment = store.read_deployment_record(plan.new.runtime_identity.deployment_record_id)
    final = promotion.model_copy(
        update={
            "deployment_record_id": deployment.record_id,
            "deploy": deployment.deploy,
            "post_deploy_update": deployment.post_deploy_update,
            "destination_health": deployment.destination_health,
        }
    )
    source = control_plane_release_tuples.build_release_tuple_record_from_artifact_manifest(
        context_name=promotion.context,
        channel_name=promotion.from_instance,
        artifact_manifest=plan.candidate,
        deployment_record_id="",
        minted_at=record.began_at.isoformat(),
    )
    tuple_id = _persist_promotion_result(store, final, deployment, source, dispatch_guard)
    return _result_from_record(record=final, release_tuple_id=tuple_id, error_message="")


def _checkpoint_chain(
    first: Callable[[str], None] | None, second: ProductionPromotionBackupGuard
) -> Callable[[str], None]:
    if first is None:
        return second

    def checkpoint(phase: str) -> None:
        second.before_provider_effect(phase, first)

    return checkpoint


def _promotion_record_id(*, context: str, from_instance: str, to_instance: str) -> str:
    from control_plane.workflows.promote import generate_promotion_record_id

    return generate_promotion_record_id(
        context_name=context,
        from_instance_name=from_instance,
        to_instance_name=to_instance,
    )


def _resolve_product_profile_key(*, product: str, context: str) -> str:
    del context
    normalized_product = product.strip()
    if not normalized_product or normalized_product == "odoo":
        raise ValueError("Odoo prod promotion requires a product-specific DB-backed profile key.")
    return normalized_product


def _read_source_tuple(
    *,
    record_store: OdooProdPromotionStore,
    request: OdooProdPromotionRequest,
    admitted_plan: OdooCutoverPlan | None = None,
    accepted_source: ReleaseTupleRecord | None = None,
) -> ReleaseTupleRecord | None:
    if not control_plane_release_tuples.should_mint_release_tuple_for_channel(
        request.from_instance
    ):
        return None
    if accepted_source is not None and admitted_plan is None:
        if accepted_source.artifact_id != request.artifact_id or (
            accepted_source.context,
            accepted_source.channel,
        ) != (request.context, request.from_instance):
            raise click.ClickException("Promotion differs from the accepted release.")
        return accepted_source
    if admitted_plan is not None:
        if (
            admitted_plan.candidate.artifact_id != request.artifact_id
            or admitted_plan.new.runtime_identity.context != request.context
        ):
            raise click.ClickException("stored source differs from its admitted cutover")
        return control_plane_release_tuples.build_release_tuple_record_from_artifact_manifest(
            context_name=request.context,
            channel_name=request.from_instance,
            artifact_manifest=admitted_plan.candidate,
            deployment_record_id="",
            minted_at=utc_now_timestamp(),
        )
    source_tuple = record_store.read_release_tuple_record(
        context_name=request.context,
        channel_name=request.from_instance,
    )
    return control_plane_release_tuples.require_source_release_tuple_for_promotion(
        record_store=record_store,
        source_tuple=source_tuple,
        artifact_id=request.artifact_id,
        context_name=request.context,
        from_channel_name=request.from_instance,
    )


def _read_deployment_record_if_present(
    *, record_store: OdooProdPromotionStore, deployment_record_id: str
) -> DeploymentRecord | None:
    if not deployment_record_id.strip():
        return None
    return record_store.read_deployment_record(deployment_record_id)


def _backup_gate_evidence(
    backup_gate: BackupGateRecord | None,
    infrastructure_backup: BackupGateEvidence | None,
) -> BackupGateEvidence:
    if backup_gate is None:
        return BackupGateEvidence()
    return BackupGateEvidence(
        required=backup_gate.required,
        status=backup_gate.status,
        evidence={
            **backup_gate.evidence,
            **{
                f"infrastructure_{key}": value
                for key, value in (
                    infrastructure_backup.evidence.items() if infrastructure_backup else ()
                )
            },
        },
    )


def _build_promotion_record(
    *,
    record_id: str,
    request: OdooProdPromotionRequest,
    deployment_record: DeploymentRecord | None,
    deployment_status: Literal["pending", "pass", "fail"],
    backup_gate: BackupGateRecord | None = None,
    infrastructure_backup: BackupGateEvidence | None = None,
    post_deploy_status: Literal["pending", "pass", "fail", "skipped"] = "skipped",
    destination_health_status: Literal["pending", "pass", "fail", "skipped"] = "skipped",
) -> PromotionRecord:
    deployment_id = "control-plane-dokploy"
    target_name = f"{request.context}-{request.to_instance}"
    if deployment_record is not None:
        deployment_id = deployment_record.deploy.deployment_id
        target_name = deployment_record.deploy.target_name
        post_deploy_status = deployment_record.post_deploy_update.status
        destination_health_status = deployment_record.destination_health.status
    return PromotionRecord(
        record_id=record_id,
        artifact_identity=ArtifactIdentityReference(artifact_id=request.artifact_id),
        deployment_record_id=deployment_record.record_id if deployment_record is not None else "",
        backup_record_id=request.backup_record_id,
        context=request.context,
        from_instance=request.from_instance,
        to_instance=request.to_instance,
        backup_gate=_backup_gate_evidence(backup_gate, infrastructure_backup),
        deploy=DeploymentEvidence(
            target_name=target_name,
            target_type="compose",
            deploy_mode="dokploy-compose-api",
            deployment_id=deployment_id,
            status=deployment_status,
        ),
        post_deploy_update=PostDeployUpdateEvidence(
            attempted=post_deploy_status != "skipped",
            status=post_deploy_status,
            detail="Odoo stable target replacement post-deploy maintenance completed."
            if post_deploy_status == "pass"
            else "Odoo stable target replacement post-deploy maintenance did not pass.",
        ),
        destination_health=HealthcheckEvidence(
            verified=destination_health_status == "pass",
            urls=deployment_record.destination_health.urls if deployment_record is not None else (),
            timeout_seconds=deployment_record.destination_health.timeout_seconds
            if deployment_record is not None
            else None,
            status=destination_health_status,
            runtime_identity_status=deployment_record.destination_health.runtime_identity_status
            if deployment_record is not None
            else "unchecked",
            runtime_identity_detail=deployment_record.destination_health.runtime_identity_detail
            if deployment_record is not None
            else "",
            observed_runtime_identity=deployment_record.destination_health.observed_runtime_identity
            if deployment_record is not None
            else None,
        ),
    )


def _write_promoted_release_tuple(
    *,
    record_store: OdooProdPromotionStore,
    source_tuple: ReleaseTupleRecord | None,
    deployment_record: DeploymentRecord,
    promotion_record: PromotionRecord,
) -> str:
    if source_tuple is None:
        return ""
    if not control_plane_release_tuples.should_mint_release_tuple_for_channel(
        promotion_record.to_instance
    ):
        return ""
    promoted_tuple = control_plane_release_tuples.build_promoted_release_tuple_record(
        source_tuple=source_tuple,
        to_channel_name=promotion_record.to_instance,
        deployment_record_id=deployment_record.record_id,
        promotion_record_id=promotion_record.record_id,
        minted_at=utc_now_timestamp(),
    )
    record_store.write_release_tuple_record(promoted_tuple)
    return promoted_tuple.tuple_id


def _result_from_record(
    *, record: PromotionRecord, release_tuple_id: str, error_message: str
) -> OdooProdPromotionResult:
    deployment_status = record.deploy.status
    return OdooProdPromotionResult(
        context=record.context,
        from_instance=record.from_instance,
        to_instance=record.to_instance,
        artifact_id=record.artifact_identity.artifact_id,
        backup_record_id=record.backup_record_id,
        infrastructure_backup_record_id=record.backup_gate.evidence.get(
            "infrastructure_backup_record_id", ""
        ),
        promotion_record_id=record.record_id,
        deployment_record_id=record.deployment_record_id,
        release_tuple_id=release_tuple_id,
        promotion_status="pass" if deployment_status == "pass" else "fail",
        deployment_status=deployment_status,
        post_deploy_status=record.post_deploy_update.status,
        destination_health_status=record.destination_health.status,
        error_message=error_message,
    )
