from collections.abc import Callable
from datetime import datetime, timezone
from typing import Annotated

from fastapi import Depends, Header, Path, Query

from control_plane.contracts.production_backup_gate import (
    ProductionBackupGateRequest,
    ProductionBackupGateWorkerRequest,
)
from control_plane.contracts.backup_policy_proposal import BackupPolicyProposalInput
from control_plane.contracts.secret_record import SecretBinding
from control_plane.production_backup_authority import plan_production_backup_authority_write
from control_plane.privileged_operation_registry import plan_backup_policy_proposal
from control_plane.contracts.product_profile_record import (
    is_exclusive_product_context,
    product_context_owner_map,
)
from control_plane.http_routes.mutation_support import (
    AcceptedEvidenceResponse,
    accepted_evidence_response,
    idempotency_scope,
    replay_idempotent_response,
    request_fingerprint,
)
from control_plane.http_routes.support import ApiRouteRegistrar, ReadRouteDependencies
from control_plane.production_backup_credentials import (
    BackupCredentialBindingRequest,
    credential_metadata,
    credential_options,
    plan_credential_bindings,
)
from control_plane.production_backup_key_generation import (
    RetiringCapturePair,
    generated_capture_keys,
    generate_capture_key_bundle,
    plan_capture_key_generation,
)
from control_plane.service_auth import (
    AuthorizationTarget,
    LaunchplaneIdentity,
    TerminalAgentIdentity,
    GitHubHumanIdentity,
    LocalAdminIdentity,
    director_agent_identity,
)
from control_plane.storage.postgres import DbOnlyMutationRequest, PostgresRecordStore
from control_plane.storage.product_authority_bundle import ProductContextOwnershipError
from control_plane.guest_capture_credentials import (
    guest_capture_metadata,
    resolve_guest_capture_values,
    SSH_PRIVATE_KEY,
    SSH_KNOWN_HOSTS,
    capture_boundary,
)
from control_plane.workflows.production_backup_gate import (
    resolve_production_backup_binding,
)
from control_plane.workflows.production_backup_provider import execute_production_backup_provider

CREDENTIAL_ROUTE = "/v1/products/{product}/environments/prod/backup-worker-bindings"
CREDENTIAL_APPLY_ROUTE = CREDENTIAL_ROUTE + "/apply"
PREFLIGHT_ROUTE = "/v1/production-backup-authority/preflight"


def resolve_backup_preflight_binding(
    store: PostgresRecordStore,
    request: ProductionBackupGateRequest,
    proposal_id: str,
) -> ProductionBackupGateWorkerRequest:
    if not proposal_id:
        return resolve_production_backup_binding(store, request)
    proposal = store.read_privileged_operation_record(proposal_id)
    if (
        proposal.descriptor_id != "production-backup-policy"
        or proposal.status != "planned"
        or not isinstance(proposal.request, BackupPolicyProposalInput)
        or (
            proposal.expires_at
            and datetime.fromisoformat(proposal.expires_at.replace("Z", "+00:00"))
            <= datetime.now(timezone.utc)
        )
    ):
        raise ValueError("A pending, current backup proposal is required.")
    authority = proposal.request.authority
    policy = authority.policy
    if (policy.product, policy.context, policy.instance, policy.promotion_action) != (
        request.product,
        request.context,
        request.instance,
        request.promotion_action,
    ):
        raise ValueError("Backup proposal does not belong to the requested lane.")
    if plan_backup_policy_proposal(store, proposal.request) != proposal.evidence:
        raise ValueError("Backup proposal authority changed.")
    plan = plan_production_backup_authority_write(record_store=store, envelope=authority)
    targets = {
        target.target_id: target
        for target in plan.future_target_records
        if target.status == "active"
    }
    if not set(policy.target_ids) <= targets.keys():
        raise ValueError("Proposed capture targets are unavailable.")
    return ProductionBackupGateWorkerRequest(
        request=request,
        policy=policy,
        source_target=targets[policy.fast_snapshot.source_target_id],
        destination_target=targets[policy.independent_backup.destination_target_id],
    )


def register_production_backup_credential_routes(
    app: ApiRouteRegistrar,
    *,
    dependencies: ReadRouteDependencies,
    mutation_identity: Callable[..., LaunchplaneIdentity],
) -> None:
    def require_access(
        identity: LaunchplaneIdentity,
        action: str,
        product: str,
        context: str,
        instance: str,
        trace: str,
    ) -> None:
        if not dependencies.authorization_allows(
            identity=identity,
            action=action,
            product=product,
            context=context,
            target=AuthorizationTarget(scope="instance", instances=(instance,)),
        ):
            raise dependencies.http_error(
                status_code=403,
                trace_id=trace,
                code="authorization_denied",
                message="Caller lacks scoped backup configuration access.",
            )

    def lane(store: object, product: str, trace: str) -> tuple[PostgresRecordStore, str, str]:
        if not isinstance(store, PostgresRecordStore):
            raise dependencies.http_error(
                status_code=503,
                trace_id=trace,
                code="database_storage_required",
                message="Worker rebinding requires database storage.",
            )
        try:
            profile = store.read_product_profile_record(product)
            lanes = [lane for lane in profile.lanes if lane.instance == "prod"]
            if len(lanes) != 1:
                raise ValueError("Product needs one recorded production lane.")
            context, instance = lanes[0].context, lanes[0].instance
            if not is_exclusive_product_context(
                context=context,
                product=product,
                owners=product_context_owner_map(store.list_product_profile_records()),
            ):
                raise ValueError("Production context must belong exclusively to this product.")
            return store, context, instance
        except (ValueError, FileNotFoundError) as error:
            raise dependencies.http_error(
                status_code=409,
                trace_id=trace,
                code="backup_credential_scope_invalid",
                message="The product production lane is unavailable or ambiguous.",
            ) from error

    def read_bindings(
        product: Annotated[str, Path(min_length=1)],
        identity: Annotated[LaunchplaneIdentity, Depends(dependencies.read_identity)],
        record_store: Annotated[object, Depends(dependencies.get_record_store)],
    ) -> AcceptedEvidenceResponse:
        trace = dependencies.next_trace_id()
        store, context, instance = lane(record_store, product, trace)
        require_access(identity, "product_environment.read", product, context, instance, trace)
        records, bindings = credential_metadata(store, context=context, instance=instance)
        return accepted_evidence_response(
            trace_id=trace,
            records={},
            result={
                "product": product,
                "context": context,
                "instance": instance,
                "credentials": credential_options(records, bindings),
                "generated_capture_keys": generated_capture_keys(store, records),
            },
        )

    def rebind(
        product: Annotated[str, Path(min_length=1)],
        body: BackupCredentialBindingRequest,
        identity: Annotated[LaunchplaneIdentity, Depends(mutation_identity)],
        record_store: Annotated[object, Depends(dependencies.get_record_store)],
        idempotency_key: Annotated[str, Header(alias="Idempotency-Key")] = "",
    ) -> AcceptedEvidenceResponse:
        trace = dependencies.next_trace_id()
        store, context, instance = lane(record_store, product, trace)
        if isinstance(identity, TerminalAgentIdentity):
            raise dependencies.http_error(
                status_code=403,
                trace_id=trace,
                code="authorization_denied",
                message="Terminal agent credentials cannot rebind worker credentials.",
            )
        require_access(
            identity,
            "product_config.apply" if body.mode == "apply" else "product_config.plan",
            product,
            context,
            instance,
            trace,
        )
        # Config access already permits creating these exact-lane worker bindings.
        fingerprint = request_fingerprint(
            {"product": product, "request": body.fingerprint_payload()}
        )
        scope = idempotency_scope(identity)
        if body.mode == "apply":
            if not idempotency_key.strip():
                raise dependencies.http_error(
                    status_code=400,
                    trace_id=trace,
                    code="idempotency_key_required",
                    message="Apply requires the original operation key.",
                )
            replay = store.prepare_db_only_mutation(
                scope=scope,
                route_path=CREDENTIAL_APPLY_ROUTE,
                idempotency_key=idempotency_key,
                request_fingerprint=fingerprint,
            )
            if replay.status == "replayed":
                assert replay.record is not None
                return replay_idempotent_response(
                    trace_id=trace, stored_record=replay.record, route_path=CREDENTIAL_APPLY_ROUTE
                )
            if replay.status not in {"missing", "released"}:
                raise dependencies.http_error(
                    status_code=409,
                    trace_id=trace,
                    code="idempotency_key_reused",
                    message="Keep the original request and operation key.",
                )
        profile = store.read_product_profile_record(product)
        records, bindings = credential_metadata(store, context=context, instance=instance)
        replacements: tuple[SecretBinding, ...]
        retiring = RetiringCapturePair()
        boundary = None
        try:
            capture_state = store.guest_capture_enrollment_state(context, instance)
            creation = None
            if body.generate_capture_key:
                plan, boundary, retiring = plan_capture_key_generation(
                    store, profile, context, instance, records, bindings, body, capture_state
                )
                replacements, enrollment = (), None
            else:
                plan, replacements, enrollment = plan_credential_bindings(
                    profile, records, bindings, body, capture_state
                )
        except ValueError as error:
            if body.mode == "apply":
                replay = store.prepare_db_only_mutation(
                    scope=scope,
                    route_path=CREDENTIAL_APPLY_ROUTE,
                    idempotency_key=idempotency_key,
                    request_fingerprint=fingerprint,
                )
                if replay.status == "replayed":
                    assert replay.record is not None
                    return replay_idempotent_response(
                        trace_id=trace,
                        stored_record=replay.record,
                        route_path=CREDENTIAL_APPLY_ROUTE,
                    )
            raise dependencies.http_error(
                status_code=409,
                trace_id=trace,
                code="backup_credential_conflict",
                message=str(error),
            ) from error
        response = accepted_evidence_response(
            trace_id=trace, records={}, result={**plan, "applied": body.mode == "apply"}
        )
        if body.mode == "dry-run":
            return response
        if body.reviewed_plan_sha256 != plan["plan_sha256"]:
            # Recheck same-key completion before classifying stale review.
            replay = store.prepare_db_only_mutation(
                scope=scope,
                route_path=CREDENTIAL_APPLY_ROUTE,
                idempotency_key=idempotency_key,
                request_fingerprint=fingerprint,
            )
            if replay.status == "replayed":
                assert replay.record is not None
                return replay_idempotent_response(
                    trace_id=trace, stored_record=replay.record, route_path=CREDENTIAL_APPLY_ROUTE
                )
            raise dependencies.http_error(
                status_code=409,
                trace_id=trace,
                code="backup_credential_conflict",
                message="Worker records changed; review a fresh dry run.",
            )
        if body.generate_capture_key:
            assert boundary is not None
            creation, enrollment, public_metadata = generate_capture_key_bundle(
                store,
                context=context,
                instance=instance,
                boundary=boundary,
                known_hosts=body.known_hosts,
                actor=scope,
                retiring=retiring,
            )
            response.result = {**plan, **public_metadata, "applied": True}
        try:
            status, receipt = store.compare_and_rebind_worker_credentials(
                expected_profile=profile,
                context=context,
                instance=instance,
                expected_records=records,
                expected_bindings=bindings,
                expected_capture_state=capture_state,
                guest_capture_credential=enrollment,
                replacements=replacements,
                reason=body.reason,
                creation=creation,
                mutation=DbOnlyMutationRequest(
                    scope=scope,
                    route_path=CREDENTIAL_APPLY_ROUTE,
                    idempotency_key=idempotency_key,
                    request_fingerprint=fingerprint,
                    lease_owner=trace,
                    response_status_code=202,
                    response_trace_id=trace,
                    response_payload=response.model_dump(mode="json"),
                ),
            )
        except (ValueError, ProductContextOwnershipError) as error:
            raise dependencies.http_error(
                status_code=409,
                trace_id=trace,
                code="backup_credential_conflict",
                message="Worker records changed before commit; review again.",
            ) from error
        if status == "replayed":
            return replay_idempotent_response(
                trace_id=trace, stored_record=receipt, route_path=CREDENTIAL_APPLY_ROUTE
            )
        if status != "written":
            raise dependencies.http_error(
                status_code=409,
                trace_id=trace,
                code="mutation_in_progress",
                message="Keep the original request and operation key.",
            )
        return response

    def preflight(
        product: Annotated[str, Query(min_length=1)],
        context: Annotated[str, Query(min_length=1)],
        instance: Annotated[str, Query(min_length=1)],
        promotion_action: Annotated[str, Query(min_length=1)],
        identity: Annotated[LaunchplaneIdentity, Depends(dependencies.read_identity)],
        record_store: Annotated[object, Depends(dependencies.get_record_store)],
        proposal_id: Annotated[str, Query(max_length=96)] = "",
    ) -> AcceptedEvidenceResponse:
        trace = dependencies.next_trace_id()
        require_access(
            identity, "production_backup_authority.read", product, context, instance, trace
        )
        if proposal_id and not (
            director_agent_identity(identity)
            or isinstance(identity, LocalAdminIdentity)
            or isinstance(identity, GitHubHumanIdentity)
            and identity.role == "admin"
        ):
            raise dependencies.http_error(
                status_code=403,
                trace_id=trace,
                code="authorization_denied",
                message="Pending backup qualification requires a Director identity. Active policy qualification remains available.",
            )
        store, expected_context, expected_instance = lane(record_store, product, trace)
        if (context, instance) != (expected_context, expected_instance):
            raise dependencies.http_error(
                status_code=409,
                trace_id=trace,
                code="backup_credential_scope_invalid",
                message="Use the product's recorded production lane.",
            )
        try:
            binding = resolve_backup_preflight_binding(
                store,
                ProductionBackupGateRequest(
                    product=product,
                    context=context,
                    instance=instance,
                    promotion_action=promotion_action,
                    backup_record_id="read-only-preflight",
                    timeout_seconds=30,
                ),
                proposal_id,
            )
            metadata = guest_capture_metadata(store, binding)
            values = resolve_guest_capture_values(store, binding)
            result = execute_production_backup_provider(
                binding,
                ssh_private_key=values.get(SSH_PRIVATE_KEY, ""),
                ssh_known_hosts=values.get(SSH_KNOWN_HOSTS, ""),
                preflight_only=True,
            )
            current = resolve_backup_preflight_binding(store, binding.request, proposal_id)
            unchanged = current == binding and metadata == guest_capture_metadata(store, current)
            return accepted_evidence_response(
                trace_id=trace,
                records={},
                result={
                    "status": result.status if unchanged else "fail",
                    "error_code": result.error_code if unchanged else "backup_authority_changed",
                    "policy_record_id": binding.policy.record_id,
                    "policy_revision": binding.policy.policy_revision,
                    "credential_binding_id": capture_boundary(
                        binding.policy, binding.source_target, binding.destination_target
                    ).event_id,
                    "boundary_status": result.evidence.get("boundary_status", "unverified")
                    if unchanged
                    else "unverified",
                    "storage_status": result.evidence.get("storage_status", "unverified")
                    if unchanged
                    else "unverified",
                    "finished_at": result.finished_at,
                    "capture_started": False,
                },
            )
        except (ValueError, FileNotFoundError) as error:
            raise dependencies.http_error(
                status_code=409,
                trace_id=trace,
                code="backup_preflight_unavailable",
                message="Backup authority or guest capture credentials are unavailable.",
            ) from error

    app.add_api_route(
        CREDENTIAL_ROUTE,
        read_bindings,
        methods=["GET"],
        response_model=AcceptedEvidenceResponse,
        operation_id="read_backup_worker_bindings",
    )
    app.add_api_route(
        CREDENTIAL_APPLY_ROUTE,
        rebind,
        methods=["POST"],
        response_model=AcceptedEvidenceResponse,
        operation_id="rebind_backup_worker_credentials",
        status_code=202,
    )
    app.add_api_route(
        PREFLIGHT_ROUTE,
        preflight,
        methods=["GET"],
        response_model=AcceptedEvidenceResponse,
        operation_id="qualify_production_backup_preflight",
    )
