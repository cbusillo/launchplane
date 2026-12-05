from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import click
from fastapi import Depends, Header, HTTPException
from fastapi.concurrency import run_in_threadpool

from control_plane.dokploy.native_copy_stream import NativeSourceAuthorizationDenied
from control_plane.durable_operation_authorization import read_active_authz_policy_record
from control_plane.http_routes.mutation_support import (
    AcceptedEvidenceResponse,
    accepted_evidence_response,
    idempotency_scope,
    replay_idempotent_response,
    request_fingerprint,
)
from control_plane.http_routes.support import ApiRouteRegistrar, ReadRouteDependencies
from control_plane.odoo_production_reset import (
    ROUTE,
    OdooProductionResetPlan,
    OdooProductionResetRequest,
    apply_reset,
    plan_reset,
)
from control_plane.service_auth import (
    GitHubHumanIdentity,
    LaunchplaneIdentity,
    director_agent_identity,
)
from control_plane.storage.postgres import DbOnlyMutationRequest, PostgresRecordStore


def _administrator_or_director_agent(
    identity: LaunchplaneIdentity, store: PostgresRecordStore
) -> bool:
    if director_agent_identity(identity):
        return True
    if not isinstance(identity, GitHubHumanIdentity):
        return False
    try:
        return read_active_authz_policy_record(store).policy.names_administrator(identity)
    except (LookupError, TypeError):
        return False


def register_odoo_production_reset_routes(
    app: ApiRouteRegistrar,
    *,
    dependencies: ReadRouteDependencies,
    mutation_identity: Callable[..., LaunchplaneIdentity],
    root: Path,
) -> None:
    def reset(
        body: OdooProductionResetRequest,
        identity: Annotated[LaunchplaneIdentity, Depends(mutation_identity)],
        record_store: Annotated[object, Depends(dependencies.get_record_store)],
        idempotency_key: Annotated[str, Header(alias="Idempotency-Key")] = "",
    ) -> AcceptedEvidenceResponse:
        trace = dependencies.next_trace_id()

        def refusal(status_code: int, code: str, message: str) -> HTTPException:
            return dependencies.http_error(
                status_code=status_code, trace_id=trace, code=code, message=message
            )

        if not isinstance(record_store, PostgresRecordStore):
            raise refusal(
                503, "database_storage_required", "The production reset needs database custody."
            )
        store: PostgresRecordStore = record_store
        if not _administrator_or_director_agent(identity, store):
            raise refusal(
                403,
                "authorization_denied",
                "The production reset requires the signed-in administrator or the Director agent.",
            )
        key = idempotency_key.strip()
        if body.mode == "apply":
            if store.database_dialect_name != "postgresql":
                raise refusal(
                    503, "postgresql_required", "The production reset needs PostgreSQL locks."
                )
            if not key or not body.reviewed_plan_sha256:
                raise refusal(
                    400, "review_required", "Apply requires the reviewed plan and a stable key."
                )
            prior = store.read_idempotency_record(
                scope=idempotency_scope(identity), route_path=ROUTE, idempotency_key=key
            )
            if prior is not None:
                if prior.request_fingerprint != request_fingerprint(body.model_dump(mode="json")):
                    raise refusal(
                        409, "reset_key_conflict", "This key belongs to another reset request."
                    )
                return replay_idempotent_response(
                    trace_id=trace, stored_record=prior, route_path=ROUTE
                )

        def receipt(outcome: OdooProductionResetPlan) -> DbOnlyMutationRequest:
            return DbOnlyMutationRequest(
                scope=idempotency_scope(identity),
                route_path=ROUTE,
                idempotency_key=key,
                request_fingerprint=request_fingerprint(body.model_dump(mode="json")),
                lease_owner=trace,
                response_status_code=202,
                response_trace_id=trace,
                response_payload=accepted_evidence_response(
                    trace_id=trace, records={}, result=outcome.model_dump(mode="json")
                ).model_dump(mode="json", exclude_none=True),
                lease_seconds=300,
            )

        def applied_plan() -> OdooProductionResetPlan:
            status, applied = apply_reset(
                store,
                root,
                body,
                retired_by=idempotency_scope(identity),
                mutation=receipt,
            )
            if status != "written":
                raise refusal(
                    409,
                    "reset_key_conflict",
                    "Keep the original reset request and key; read its receipt.",
                )
            return applied

        try:
            plan = plan_reset(store, root, body) if body.mode == "dry-run" else applied_plan()
            return accepted_evidence_response(
                trace_id=trace, records={}, result=plan.model_dump(mode="json")
            )
        except NativeSourceAuthorizationDenied:
            raise refusal(
                403, "authorization_denied", "The production host refused the reset's storage step."
            )
        except ValueError as error:
            raise refusal(
                409,
                "production_reset_refused",
                f"{error} Read the lane again with a dry run; each reset step converges.",
            )
        except (FileNotFoundError, OSError, click.ClickException):
            raise refusal(
                503,
                "production_reset_evidence_unavailable",
                "The lane's records or provider could not be read. Read the lane again with a dry run.",
            )

    async def reset_route(
        body: OdooProductionResetRequest,
        identity: Annotated[LaunchplaneIdentity, Depends(mutation_identity)],
        record_store: Annotated[object, Depends(dependencies.get_record_store)],
        idempotency_key: Annotated[str, Header(alias="Idempotency-Key")] = "",
    ) -> AcceptedEvidenceResponse:
        return await run_in_threadpool(reset, body, identity, record_store, idempotency_key)

    app.add_api_route(
        ROUTE,
        reset_route,
        methods=["POST"],
        status_code=202,
        response_model=AcceptedEvidenceResponse,
        response_model_exclude_none=True,
        operation_id="reset_never_live_odoo_production",
        summary="Reset a never-live Odoo production lane to empty",
        responses={
            code: {"model": dependencies.error_response_model} for code in (400, 401, 403, 409, 503)
        },
    )
