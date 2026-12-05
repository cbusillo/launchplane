from contextlib import nullcontext
from pathlib import Path
from typing import Literal
from collections.abc import Callable

import click
from pydantic import BaseModel, ConfigDict, Field, model_validator

from control_plane.browser_route_repair import BrowserRouteRepairRequest
from control_plane.dokploy_empty_automation import (
    EmptyAutomationReview,
    OPERATION as EMPTY_AUTOMATION_OPERATION,
)
from control_plane.contracts.compose_setup_recovery import RetainedComposeSetup
from control_plane.generic_web_onboarding import GenericWebOnboardingIntent
from control_plane.contracts.deploy_target import DeployedTargetReference
from control_plane.contracts.dokploy_target_id_record import DokployTargetIdRecord
from control_plane.contracts.public_hosts import retained_hostname_identity
from control_plane.contracts.dokploy_target_record import (
    DokployTargetPolicies,
    DokployTargetRecord,
)
from control_plane.storage.postgres import PostgresRecordStore
from control_plane.workflows.dokploy_target_adoption import (
    APPLICATION_CREATE_PATH,
    PROJECT_CREATE_PATH,
    ENVIRONMENT_CREATE_PATH,
    COMPOSE_CREATE_PATH,
    DokployComposeTargetCreateResult,
    DokployTargetDomainRepairResult,
    DokployTargetAdoptionResult,
    DokployTargetCreateResult,
    adopt_dokploy_target,
    create_dokploy_application_target,
    create_dokploy_compose_target,
    repair_dokploy_target_domain_authority,
)
from control_plane.workflows.ship import utc_now_timestamp
from control_plane.dokploy import api as dokploy_api
from control_plane.dokploy import source as dokploy_source
from control_plane.dokploy import compose as dokploy_compose


CREATE_COMPOSE_SOURCE_LABEL = "service:dokploy-targets:setup:create-compose"
CREATE_APPLICATION_SOURCE_LABEL = "service:dokploy-targets:setup:create-application"
# Id-record labels of targets the setup route created empty.
EMPTY_TARGET_SETUP_SOURCE_LABELS = frozenset(
    {CREATE_COMPOSE_SOURCE_LABEL, CREATE_APPLICATION_SOURCE_LABEL}
)


class TestingTargetSourceEvidenceUnavailable(ValueError):
    def __init__(self) -> None:
        super().__init__("Current testing Compose source evidence is unavailable.")


def require_empty_testing_target_creation(
    record_store: PostgresRecordStore,
    request: "DokployTargetSetupEnvelope",
    *,
    product: str,
    control_plane_root_path: Path,
    read_provider_source: bool = True,
    allocation_scope: str = "",
    allocation_key: str = "",
) -> None:
    """Stage new empty resources without borrowing authority over an existing lane."""
    from control_plane.authz_candidate_preparation import (
        is_exclusive_product_lane_context,
        product_context_owners,
    )

    if not request.state_volume_path:
        from control_plane.application_state_volume import require_no_held_state_volume

        require_no_held_state_volume(
            record_store,
            request.context,
            original_scope=allocation_scope,
            original_key=allocation_key,
        )

    if (
        request.operation not in {"create-compose", "create-application"}
        or request.instance != "testing"
        or request.project_id
        or request.environment_id
        or request.target_id
        or request.replaces_operation_id
        or request.source_type != "raw"
        or request.custom_git_branch
        or request.domains
        or request.runtime_port is not None
        or not request.project_name
        or not request.environment_name
        or not request.server_id
        or (
            request.operation == "create-compose"
            and request.expected_current_provider_target is not None
        )
    ):
        raise ValueError("First testing setup only creates an empty target in new placement.")
    profile = record_store.read_product_profile_record(product)
    if profile.lifecycle_state != "active" or not is_exclusive_product_lane_context(
        context=request.context,
        product=product,
        owners=product_context_owners(record_store),
    ):
        raise ValueError("First testing setup requires an active exclusive context owner.")
    if request.operation == "create-application":
        _require_never_deployed_testing_target(
            record_store,
            request,
            control_plane_root_path=control_plane_root_path,
            read_provider_source=read_provider_source,
        )
        return
    if any(
        lane.instance == request.instance for lane in profile.lanes
    ) and _lane_has_usage_or_data_commitments(record_store, request):
        raise ValueError("First testing setup cannot change a lane that has deployed.")
    _require_no_target_authority(record_store, request)


def _require_no_target_authority(
    record_store: PostgresRecordStore, request: "DokployTargetSetupEnvelope"
) -> None:
    for read in (
        record_store.read_dokploy_target_record,
        record_store.read_dokploy_target_id_record,
        record_store.read_provider_target_record,
    ):
        try:
            read(context_name=request.context, instance_name=request.instance)
        except FileNotFoundError:
            continue
        raise ValueError("First target setup cannot replace existing target authority.")


def _lane_has_usage_or_data_commitments(
    record_store: PostgresRecordStore, request: "DokployTargetSetupEnvelope"
) -> bool:
    return bool(
        record_store.list_deployment_records(
            context_name=request.context, instance_name=request.instance
        )
    ) or _environment_inventory_exists(record_store, request)


def _environment_inventory_exists(
    record_store: PostgresRecordStore, request: "DokployTargetSetupEnvelope"
) -> bool:
    try:
        record_store.read_environment_inventory(
            context_name=request.context, instance_name=request.instance
        )
    except FileNotFoundError:
        return False
    return True


def _require_never_deployed_testing_target(
    record_store: PostgresRecordStore,
    request: "DokployTargetSetupEnvelope",
    *,
    control_plane_root_path: Path,
    read_provider_source: bool,
) -> None:
    """Allow a conventional application lane to replace only a target that never ran.

    Replacement needs positive evidence that nobody used the lane: Launchplane
    created the target empty itself, no deploy passed and no artifact was ever
    current there. An isolation-staging hold stops deploys while the caller holds
    the target's deploy lock; a staff-testing hold means people are using it.
    The caller names the exact target it replaces; any other authority refuses.
    """
    if any(
        record.deploy.status == "pass"
        for record in record_store.list_deployment_records(
            context_name=request.context, instance_name=request.instance
        )
    ):
        raise ValueError("First testing setup cannot replace a testing lane that has deployed.")
    if _environment_inventory_exists(record_store, request):
        raise ValueError("First testing setup cannot replace a testing lane that has served.")
    expected = request.expected_current_provider_target
    try:
        current = record_store.read_provider_target_record(
            context_name=request.context, instance_name=request.instance
        )
    except FileNotFoundError:
        current = None
    if expected is None:
        for read in (
            record_store.read_dokploy_target_record,
            record_store.read_dokploy_target_id_record,
        ):
            try:
                read(context_name=request.context, instance_name=request.instance)
            except FileNotFoundError:
                continue
            raise ValueError("First testing setup cannot replace existing target authority.")
        if current is None:
            return
    if current is None or current.to_deployed_target_reference() != expected:
        raise ValueError("First testing setup requires the exact current testing target.")
    target = record_store.read_dokploy_target_record(
        context_name=request.context, instance_name=request.instance
    )
    # Only binding a target writes its id record, so that label names its creator;
    # later writers such as holds relabel the target record itself.
    created_by = record_store.read_dokploy_target_id_record(
        context_name=request.context, instance_name=request.instance
    ).source_label
    if (
        created_by not in EMPTY_TARGET_SETUP_SOURCE_LABELS
        or (target.target_type != "compose" and target.source_type not in {"", "raw"})
        or target.custom_git_url
        or target.custom_git_branch
        or target.domains
        or target.public_hosts
    ):
        raise ValueError("First testing setup replaces only a target Launchplane created empty.")
    hold = target.policies.staff_testing_hold
    if hold is None or hold.purpose != "isolation_staging":
        raise ValueError("First testing setup replacement requires an isolation-staging hold.")
    if target.target_type == "compose" and read_provider_source:
        from control_plane.dokploy.target_source_setup import require_empty_compose_source

        try:
            host, token = dokploy_source.read_dokploy_config(
                control_plane_root=control_plane_root_path
            )
            live = fetch_dokploy_target_payload_for_setup(host, token, "compose", current.target_id)
        except (OSError, ValueError, click.ClickException) as error:
            raise TestingTargetSourceEvidenceUnavailable() from error
        require_empty_compose_source(live, current.target_id)


def first_production_target_lock_name(context: str) -> str:
    return f"first-production-target:{context}"


def require_no_unresolved_production_setup(
    record_store: PostgresRecordStore, *, context: str, target_id: str, own_record_id: str = ""
) -> None:
    require_no_held_production_target_work(
        record_store, context=context, target_id=target_id, own_record_id=own_record_id
    )
    if record_store.list_odoo_stable_target_replacement_operation_records(
        context_name=context, instance_name="prod"
    ):
        raise ValueError("An existing production operation requires its original lifecycle.")


def require_no_held_production_target_work(
    record_store: PostgresRecordStore, *, context: str, target_id: str, own_record_id: str = ""
) -> None:
    for row in record_store.list_held_provider_target_reservations():
        if row.record_id == own_record_id:
            continue
        origin = record_store.read_provider_target_origin(row)
        if row.provider_target_key == first_production_target_lock_name(context) or (
            origin is not None
            and origin.origin.provider_id == "dokploy"
            and origin.origin.target_id == target_id
        ):
            raise ValueError("An original setup or physical-target operation is unresolved.")


def require_first_production_target_creation(
    record_store: PostgresRecordStore,
    request: "DokployTargetSetupEnvelope",
    *,
    product: str,
) -> None:
    from control_plane.authz_candidate_preparation import (
        is_exclusive_product_lane_context,
        product_context_owners,
    )

    new_placement = bool(request.project_name and request.environment_name)
    if (
        request.operation != "create-compose"
        or request.instance != "prod"
        or request.target_id
        or request.replaces_operation_id
        or request.expected_current_provider_target is not None
        or request.state_volume_path
        or request.onboarding is not None
        or request.source_type != "raw"
        or request.custom_git_branch
        or request.runtime_port is not None
        or not request.server_id
        or bool(request.environment_id) == new_placement
        or (request.project_id and not request.environment_id)
    ):
        raise ValueError("First production setup only creates one empty compose.")
    profile = record_store.read_product_profile_record(product)
    if (
        profile.lifecycle_state != "active"
        or profile.production_use == "live"
        or not is_exclusive_product_lane_context(
            context=request.context,
            product=product,
            owners=product_context_owners(record_store),
        )
    ):
        raise ValueError("First production setup requires an active owner that is not Live.")
    if _lane_has_usage_or_data_commitments(record_store, request):
        raise ValueError("First production setup cannot change a lane that has deployed.")
    _require_no_target_authority(record_store, request)
    requested_hosts = {retained_hostname_identity(host) for host in request.domains}
    for target in record_store.list_dokploy_target_records():
        if requested_hosts & target.hostname_claims:
            raise ValueError("First production setup cannot claim another lane's hostname.")


def require_empty_owned_environment(
    record_store: PostgresRecordStore,
    request: "DokployTargetSetupEnvelope",
    *,
    control_plane_root_path: Path,
) -> None:
    if not request.environment_id:
        return
    from control_plane.dokploy_inventory import (
        InventoryUnavailable,
        read_dokploy_project_membership,
    )

    try:
        host, token = dokploy_source.read_dokploy_config(control_plane_root=control_plane_root_path)
        projects = read_dokploy_project_membership(host=host, token=token)
    except (InventoryUnavailable, OSError, ValueError, click.ClickException) as error:
        raise ValueError("The provider environment could not be confirmed empty.") from error
    matches = [
        (project, environment)
        for project in projects
        for environment in project.environments
        if environment.environment_id == request.environment_id
    ]
    if len(matches) != 1 or request.project_id not in {"", matches[0][0].project_id}:
        raise ValueError("The provider environment was not found in the named project.")
    project, environment = matches[0]
    if environment.targets:
        raise ValueError("The provider environment is not empty.")
    project_target_ids = {
        target.target_id for sibling in project.environments for target in sibling.targets
    }
    if _contexts_recording_targets(record_store, project_target_ids) != {request.context}:
        raise ValueError("The provider project does not belong only to this product's context.")


def _contexts_recording_targets(
    record_store: PostgresRecordStore, target_ids: set[str]
) -> set[str]:
    return {
        record.context
        for record in record_store.list_dokploy_target_id_records()
        if record.target_id in target_ids
    } | {
        record.context
        for record in record_store.list_physical_provider_target_records()
        if record.target_id in target_ids
    }


class DokployTargetSetupEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(default=1, ge=1)
    mode: Literal["dry-run", "apply", "readback"] = "dry-run"
    operation: Literal[
        "adopt",
        "create-application",
        "create-compose",
        "complete-compose-source",
        "disable-empty-compose-auto-deploy",
        "prune-compose-domain",
        "reconcile-compose-domain",
        "repair-domain-authority",
    ]
    product: str = "launchplane"
    context: str
    instance: str
    target_type: Literal["application", "compose"] = "compose"
    target_id: str = ""
    target_name: str = ""
    project_id: str = ""
    project_name: str = ""
    project_description: str = ""
    environment_id: str = ""
    environment_name: str = ""
    environment_description: str = ""
    server_id: str = ""
    app_name: str = ""
    description: str = ""
    source_git_ref: str = "origin/main"
    source_type: str = "raw"
    compose_path: str = "docker-compose.yml"
    custom_git_branch: str = ""
    healthcheck_path: str = ""
    domains: tuple[str, ...] = ()
    runtime_port: int | None = Field(default=None, ge=1, le=65535)
    deploy_timeout_seconds: int | None = Field(default=None, ge=1)
    retain_allocation: bool = False
    expected_allocation_custody_sha256: str = ""
    retain_state_volume_allocation: bool = False
    expected_state_volume_custody_sha256: str = ""
    state_volume_path: str = ""
    state_volume_plan_id: str = ""
    expected_plan_sha256: str = ""
    expected_compose_recovery_sha256: str = Field(default="", exclude_if=lambda value: not value)
    retained_compose_setup: RetainedComposeSetup | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    onboarding: GenericWebOnboardingIntent | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    reviewed_onboarding_plan_sha256: str = Field(default="", exclude_if=lambda value: not value)
    reviewed_target_request_sha256: str = Field(default="", exclude_if=lambda value: not value)
    browser_review: BrowserRouteRepairRequest | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    automation_review: EmptyAutomationReview | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    expected_current_provider_target: DeployedTargetReference | None = None
    expected_current_provider_target_fingerprint: str = Field(default="", max_length=256)
    replaces_operation_id: str = ""
    confirmation: str = ""
    reason: str = ""

    @property
    def expected_confirmation(self) -> str:
        return "APPLY DOKPLOY TARGET SETUP"

    @model_validator(mode="after")
    def _validate_setup(self) -> "DokployTargetSetupEnvelope":
        supplied_fields = self.model_fields_set.copy()
        if self.operation == EMPTY_AUTOMATION_OPERATION:
            allowed = {
                "schema_version",
                "mode",
                "operation",
                "product",
                "context",
                "instance",
                "target_type",
                "target_id",
                "project_id",
                "environment_id",
                "server_id",
                "expected_current_provider_target",
                "automation_review",
                "confirmation",
                "reason",
            }
            if (
                supplied_fields - allowed
                or self.instance != "prod"
                or self.target_type != "compose"
                or not all((self.target_id, self.project_id, self.environment_id, self.server_id))
                or self.expected_current_provider_target is None
                or (self.mode == "dry-run") != (self.automation_review is None)
            ):
                raise ValueError(
                    "Empty automation setup requires an exact original production review."
                )
        elif self.automation_review is not None:
            raise ValueError("Automation review only supports original empty automation setup.")
        if self.retained_compose_setup is not None or self.expected_compose_recovery_sha256:
            if (
                self.operation != "create-compose"
                or self.instance != "prod"
                or self.environment_id
                or self.project_id
                or not self.project_name
            ):
                raise ValueError(
                    "Compose recovery only continues original first-production new placement."
                )
        if (
            self.mode == "readback"
            and self.operation == "create-compose"
            and (
                self.instance != "prod"
                or self.project_id
                or self.environment_id
                or not self.project_name
            )
        ):
            raise ValueError("Compose readback requires original first-production new placement.")
        if self.browser_review is not None:
            if self.operation != "repair-domain-authority":
                raise ValueError("Browser review is only supported for domain authority repair.")
            allowed = {
                "schema_version",
                "mode",
                "operation",
                "product",
                "context",
                "instance",
                "reason",
                "confirmation",
                "browser_review",
            }
            if supplied_fields - allowed:
                raise ValueError(
                    "Browser domain repair derives its provider authority from the lane."
                )
            self.browser_review.validate_mode(self.mode)
        if self.product.strip() != "launchplane":
            raise ValueError("Dokploy target setup requires product 'launchplane'.")
        self.product = "launchplane"
        self.context = self.context.strip()
        self.instance = self.instance.strip()
        self.target_id = self.target_id.strip()
        self.target_name = self.target_name.strip()
        self.project_id = self.project_id.strip()
        self.project_name = self.project_name.strip()
        self.environment_id = self.environment_id.strip()
        self.environment_name = self.environment_name.strip()
        self.server_id = self.server_id.strip()
        self.app_name = self.app_name.strip()
        self.source_git_ref = self.source_git_ref.strip() or "origin/main"
        self.source_type = self.source_type.strip() or "raw"
        self.compose_path = self.compose_path.strip() or "docker-compose.yml"
        self.custom_git_branch = self.custom_git_branch.strip()
        if (
            self.state_volume_path
            or self.state_volume_plan_id
            or self.expected_plan_sha256
            or self.retain_state_volume_allocation
            or self.expected_state_volume_custody_sha256
        ):
            from control_plane.application_state_volume import validate_volume_request

            validate_volume_request(self)
        elif (
            (
                self.mode == "readback"
                and not (self.operation == "create-compose" and self.instance == "prod")
                and self.operation != EMPTY_AUTOMATION_OPERATION
            )
            or self.retain_allocation
            or self.expected_allocation_custody_sha256
        ):
            from control_plane.application_state_volume import validate_ordinary_allocation_request

            validate_ordinary_allocation_request(self)
        if self.state_volume_path and (
            self.retain_allocation or self.expected_allocation_custody_sha256
        ):
            raise ValueError("Storage retention uses its original state-volume custody fields.")
        if self.replaces_operation_id and (
            self.operation != "create-compose"
            or self.instance != "testing"
            or self.expected_current_provider_target is None
            or self.project_id
            or self.environment_id
            or self.target_id
            or self.custom_git_branch
            or self.source_type != "raw"
            or self.domains
            or self.runtime_port is not None
            or not self.project_name
            or not self.environment_name
        ):
            raise ValueError(
                "Disposable rebuilding only creates a fresh empty testing compose in new placement."
            )
        if self.custom_git_branch:
            if "compose_path" not in supplied_fields:
                raise ValueError("Repository source setup requires an explicit compose path.")
            from control_plane.dokploy.target_source_setup import validate_compose_source_inputs

            validate_compose_source_inputs(self.custom_git_branch, self.compose_path)
            if self.operation not in {"create-compose", "complete-compose-source"}:
                raise ValueError("Repository source inputs require compose creation or completion.")
        if self.operation == "complete-compose-source":
            if self.instance != "testing" or not self.custom_git_branch:
                raise ValueError("Source completion requires testing and an explicit branch.")
            allowed = {
                "schema_version",
                "mode",
                "operation",
                "product",
                "context",
                "instance",
                "custom_git_branch",
                "compose_path",
                "confirmation",
                "reason",
            }
            if supplied_fields - allowed:
                raise ValueError("Source completion accepts only branch and compose path inputs.")
        self.healthcheck_path = self.healthcheck_path.strip()
        self.confirmation = self.confirmation.strip()
        self.reason = self.reason.strip()
        self.domains = tuple(domain.strip() for domain in self.domains if domain.strip())
        if not self.context:
            raise ValueError("Dokploy target setup requires context.")
        if not self.instance:
            raise ValueError("Dokploy target setup requires instance.")
        if self.operation == "adopt" and not self.target_id:
            raise ValueError("Dokploy target adoption requires target_id.")
        if self.expected_current_provider_target_fingerprint and (
            self.operation != "repair-domain-authority" or self.mode != "dry-run"
        ):
            raise ValueError("Comparison fingerprints support domain-authority dry runs only.")
        if self.operation == "repair-domain-authority" and self.browser_review is None:
            if not self.target_id:
                raise ValueError("Dokploy domain authority repair requires target_id.")
            if not self.domains:
                raise ValueError("Dokploy domain authority repair requires domains.")
            if self.expected_current_provider_target is None:
                raise ValueError(
                    "Dokploy domain authority repair requires expected_current_provider_target."
                )
        if self.operation == "create-application" and not self.target_name:
            raise ValueError("Dokploy application target creation requires target_name.")
        if self.operation == "create-compose":
            if not self.target_name:
                raise ValueError("Dokploy compose target creation requires target_name.")
            if not self.server_id:
                raise ValueError("Dokploy compose target creation requires server_id.")
        if self.runtime_port is not None and self.operation not in {
            "create-compose",
            "reconcile-compose-domain",
        }:
            raise ValueError(
                "Dokploy target setup runtime_port is only supported for create-compose or reconcile-compose-domain."
            )
        if self.runtime_port is not None and not self.domains:
            raise ValueError("Dokploy target setup runtime_port requires at least one domain.")
        if self.operation == "reconcile-compose-domain":
            if not self.domains:
                raise ValueError("Dokploy compose domain reconciliation requires domains.")
            if self.runtime_port is None:
                raise ValueError("Dokploy compose domain reconciliation requires runtime_port.")
        if self.operation == "prune-compose-domain" and not self.domains:
            raise ValueError("Dokploy compose domain prune requires domains.")
        if self.healthcheck_path and not self.healthcheck_path.startswith("/"):
            raise ValueError("Dokploy target setup healthcheck_path must start with /.")
        if self.onboarding is not None:
            from control_plane.onboarding_target import validate_onboarding_target_request

            validate_onboarding_target_request(self)
        elif self.reviewed_onboarding_plan_sha256 or self.reviewed_target_request_sha256:
            raise ValueError("Onboarding review digests require the new-product intent.")
        return self


class DokployComposeDomainPartialError(RuntimeError):
    """A route operation was attempted; provider and tracked state need reconciliation."""

    def __init__(
        self,
        *,
        request: DokployTargetSetupEnvelope,
        compose_id: str,
        completed_domain_ids: list[str],
        pending_domain: str,
        stage: str,
    ) -> None:
        super().__init__(
            "Compose domain setup outcome is uncertain; inspect provider routes and tracked "
            "records before retrying."
        )
        self.recovery: dict[str, object] = {
            "operation": request.operation,
            "context": request.context,
            "instance": request.instance,
            "compose_id": compose_id,
            "completed_domain_ids": list(completed_domain_ids),
            "pending_domain": pending_domain,
            "stage": stage,
            "outcome": "unknown",
        }


class DokployComposeDomainRoutePreview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str
    domain_id: str | None = None
    path: str | None = None
    internal_path: str | None = None
    service_name: str | None = None
    port: int | None = None
    https: bool | None = None
    certificate_type: str | None = None
    strip_path: bool | None = None
    custom_cert_resolver: str | None = None
    application_id: str | None = None
    preview_deployment_id: str | None = None
    selected_for_rewrite: bool


class DokployComposeDomainReconcileResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    applied: bool
    target_record: DokployTargetRecord
    target_id_record: DokployTargetIdRecord
    domains: tuple[str, ...]
    runtime_port: int
    route_domain_ids: tuple[str, ...] = ()
    existing_routes: tuple[DokployComposeDomainRoutePreview, ...] = ()
    warnings: tuple[str, ...] = ()


class DokployComposeDomainPruneResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    applied: bool
    target_record: DokployTargetRecord
    target_id_record: DokployTargetIdRecord
    domains: tuple[str, ...]
    matched_domain_ids: tuple[str, ...] = ()
    deleted_domain_ids: tuple[str, ...] = ()
    missing_domains: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def mutate_dokploy_payload_for_target_setup(
    host: str,
    token: str,
    path: str,
    payload: dict[str, dokploy_api.JsonValue],
) -> dict[str, dokploy_api.JsonValue]:
    response = dokploy_api.dokploy_request(
        host=host,
        token=token,
        path=path,
        method="POST",
        payload=payload,
    )
    response_object = dokploy_api.as_json_object(response)
    if response_object is None:
        raise click.ClickException(f"Dokploy API POST {path} returned an invalid response.")
    return response_object


def fetch_dokploy_compose_domains_for_target_setup(
    *,
    host: str,
    token: str,
    compose_id: str,
) -> tuple[dict[str, dokploy_api.JsonValue], ...]:
    response = dokploy_api.dokploy_request(
        host=host,
        token=token,
        path="/api/domain.byComposeId",
        query={"composeId": compose_id},
    )
    if not isinstance(response, list):
        raise click.ClickException(
            f"Dokploy domain lookup for compose {compose_id} returned an invalid response."
        )
    domains: list[dict[str, dokploy_api.JsonValue]] = []
    for raw_domain in response:
        domain = dokploy_api.as_json_object(raw_domain)
        if domain is not None:
            domains.append(domain)
    return tuple(domains)


def fetch_dokploy_target_domains_for_setup(
    host: str,
    token: str,
    target_type: str,
    target_id: str,
) -> tuple[dict[str, dokploy_api.JsonValue], ...]:
    if target_type == "compose":
        return fetch_dokploy_compose_domains_for_target_setup(
            host=host,
            token=token,
            compose_id=target_id,
        )
    if target_type == "application":
        return dokploy_api.fetch_dokploy_application_domains(
            host=host,
            token=token,
            application_id=target_id,
        )
    raise ValueError(f"Unsupported Dokploy target type: {target_type}")


def delete_dokploy_domain_for_target_setup(*, host: str, token: str, domain_id: str) -> None:
    dokploy_api.dokploy_request(
        host=host,
        token=token,
        path="/api/domain.delete",
        method="POST",
        payload={"domainId": domain_id},
    )


def _dokploy_domain_matches_tracked_compose_web_route(
    *,
    provider_domain: dict[str, dokploy_api.JsonValue],
    compose_id: str,
    domain_host: str,
) -> bool:
    if str(provider_domain.get("host") or "").strip() != domain_host:
        return False
    provider_compose_id = str(provider_domain.get("composeId") or "").strip()
    if provider_compose_id and provider_compose_id != compose_id:
        return False
    domain_type = str(provider_domain.get("domainType") or "").strip()
    if domain_type and domain_type != "compose":
        return False
    service_name = str(provider_domain.get("serviceName") or "").strip()
    if service_name and service_name != "web":
        return False
    route_path = str(provider_domain.get("path") or "/").strip() or "/"
    if route_path != "/":
        return False
    internal_path = str(provider_domain.get("internalPath") or "/").strip() or "/"
    return internal_path == "/"


def fetch_dokploy_target_payload_for_setup(
    host: str,
    token: str,
    target_type: str,
    target_id: str,
) -> dict[str, dokploy_api.JsonValue]:
    return dokploy_api.fetch_dokploy_target_payload(
        host=host,
        token=token,
        target_type=target_type,
        target_id=target_id,
    )


def dokploy_target_setup_result_payload(result: BaseModel) -> dict[str, object]:
    payload = result.model_dump(mode="json")
    if isinstance(result, DokployComposeDomainReconcileResult):
        payload.pop("route_domain_ids", None)
    record = payload.get("target_record")
    if isinstance(record, dict):
        env_payload = record.pop("env", None)
        if isinstance(env_payload, dict):
            record["env_keys"] = sorted(str(key) for key in env_payload)
            record["env_value_count"] = len(env_payload)
    return payload


def execute_dokploy_target_setup(
    *,
    control_plane_root_path: Path,
    record_store: PostgresRecordStore,
    request: DokployTargetSetupEnvelope,
    required_context_owner: tuple[str, str] | None = None,
    disposable_checkpoint: Callable[[], None] | None = None,
    disposable_before_create: Callable[[str], None] | None = None,
    disposable_placement: tuple[str, str] | None = None,
    director_source_completion: bool = False,
    director_empty_domain: bool = False,
    application_mutate: Callable[
        [str, str, str, dict[str, dokploy_api.JsonValue]], dict[str, dokploy_api.JsonValue]
    ]
    | None = None,
    lane_lock_held: bool = False,
    compose_mutate: Callable[[str, str, str, dokploy_api.JsonObject], dokploy_api.JsonObject]
    | None = None,
) -> dict[str, object]:
    from control_plane.application_state_volume import LANE_LOCK_PREFIX

    lock = (
        record_store.testing_replacement_execution_lock(LANE_LOCK_PREFIX + request.context)
        if request.mode == "apply" and request.instance == "testing" and not lane_lock_held
        else nullcontext(lambda: None)
    )
    with lock as check:
        if check is None:
            raise ValueError("Testing lane setup is busy; keep the original operation.")
        check()
        return _execute_dokploy_target_setup(
            control_plane_root_path=control_plane_root_path,
            record_store=record_store,
            request=request,
            required_context_owner=required_context_owner,
            disposable_checkpoint=disposable_checkpoint,
            disposable_before_create=disposable_before_create,
            disposable_placement=disposable_placement,
            director_source_completion=director_source_completion,
            director_empty_domain=director_empty_domain,
            application_mutate=application_mutate,
            compose_mutate=compose_mutate,
        )


def _execute_dokploy_target_setup(
    *,
    control_plane_root_path: Path,
    record_store: PostgresRecordStore,
    request: DokployTargetSetupEnvelope,
    required_context_owner: tuple[str, str] | None = None,
    disposable_checkpoint: Callable[[], None] | None = None,
    disposable_before_create: Callable[[str], None] | None = None,
    disposable_placement: tuple[str, str] | None = None,
    director_source_completion: bool = False,
    director_empty_domain: bool = False,
    compose_mutate: Callable[[str, str, str, dokploy_api.JsonObject], dokploy_api.JsonObject]
    | None = None,
    application_mutate: Callable[
        [str, str, str, dict[str, dokploy_api.JsonValue]], dict[str, dokploy_api.JsonValue]
    ]
    | None = None,
) -> dict[str, object]:
    if request.state_volume_path and application_mutate is None:
        raise ValueError("State-volume creation requires its reviewed durable service operation.")
    if (
        request.mode in {"dry-run", "apply"}
        and request.instance == "testing"
        and not request.state_volume_path
        and application_mutate is None
    ):
        from control_plane.application_state_volume import require_no_held_state_volume

        require_no_held_state_volume(record_store, request.context)

    def mutate_setup(
        host: str, token: str, path: str, payload: dict[str, dokploy_api.JsonValue]
    ) -> dict[str, dokploy_api.JsonValue]:
        if disposable_checkpoint is not None:
            if path not in {
                PROJECT_CREATE_PATH,
                ENVIRONMENT_CREATE_PATH,
                COMPOSE_CREATE_PATH,
                APPLICATION_CREATE_PATH,
            }:
                raise ValueError(
                    "Disposable rebuilding cannot mutate an existing provider resource."
                )
            disposable_checkpoint()
            if disposable_before_create is not None:
                disposable_before_create(path)
        return mutate_dokploy_payload_for_target_setup(host, token, path, payload)

    apply_changes = request.mode == "apply"
    if {retained_hostname_identity(host) for host in request.domains}.intersection(
        retained_hostname_identity(host) for host in record_store.retained_disposable_hostnames()
    ):
        raise ValueError("A hostname remains reserved by retained testing custody.")
    if disposable_placement is not None and disposable_checkpoint is None:
        raise ValueError("Resuming fresh placement requires its service-owned checkpoint.")
    ensure_dokploy_target_setup_context_is_not_historical(
        record_store=record_store,
        context=request.context,
    )
    if request.operation == "complete-compose-source":
        from control_plane.dokploy_compose_source_setup import complete_compose_source

        return complete_compose_source(
            control_plane_root_path=control_plane_root_path,
            record_store=record_store,
            request=request,
            director_agent=director_source_completion,
        )
    source_profile = None
    source_url = ""
    if disposable_checkpoint is not None:
        if required_context_owner is None:
            raise ValueError("Disposable rebuilding requires its exact recorded product owner.")
        disposable_checkpoint()
        source_profile = record_store.read_product_profile_record(required_context_owner[0])

    def fetch_setup(
        host: str, token: str, target_type: Literal["application", "compose"], target_id: str
    ) -> dict[str, dokploy_api.JsonValue]:
        if disposable_checkpoint is not None:
            disposable_checkpoint()
        payload = fetch_dokploy_target_payload_for_setup(host, token, target_type, target_id)
        if disposable_checkpoint is not None:
            disposable_checkpoint()
        return payload

    if request.operation == "create-compose" and request.custom_git_branch:
        from control_plane.dokploy_compose_source_setup import resolve_compose_source_profile
        from control_plane.dokploy.target_source_setup import repository_source_url

        source_profile = resolve_compose_source_profile(record_store, request.context)
        source_url = repository_source_url(source_profile.repository)
    host, token = dokploy_source.read_dokploy_config(control_plane_root=control_plane_root_path)
    result: (
        DokployTargetAdoptionResult
        | DokployTargetCreateResult
        | DokployComposeTargetCreateResult
        | DokployComposeDomainReconcileResult
        | DokployComposeDomainPruneResult
        | DokployTargetDomainRepairResult
    )
    if request.operation == "adopt":
        result = adopt_dokploy_target(
            record_store=record_store,
            host=host,
            token=token,
            context=request.context,
            instance=request.instance,
            target_type=request.target_type,
            target_id=request.target_id,
            project_name=request.project_name,
            target_name=request.target_name,
            source_git_ref=request.source_git_ref,
            healthcheck_path=request.healthcheck_path,
            domains=request.domains,
            deploy_timeout_seconds=request.deploy_timeout_seconds,
            expected_current_provider_target=request.expected_current_provider_target,
            source_label="service:dokploy-targets:setup:adopt",
            apply=apply_changes,
            fetch_target_payload=fetch_setup
            if disposable_checkpoint
            else fetch_dokploy_target_payload_for_setup,
        )
    elif request.operation == "repair-domain-authority":
        if request.expected_current_provider_target is None:
            raise ValueError(
                "Dokploy domain authority repair requires expected_current_provider_target."
            )
        result = repair_dokploy_target_domain_authority(
            record_store=record_store,
            host=host,
            token=token,
            context=request.context,
            instance=request.instance,
            target_type=request.target_type,
            target_id=request.target_id,
            domains=request.domains,
            expected_current_provider_target=request.expected_current_provider_target,
            expected_current_provider_target_fingerprint=request.expected_current_provider_target_fingerprint,
            apply=apply_changes,
            fetch_target_payload=fetch_setup
            if disposable_checkpoint
            else fetch_dokploy_target_payload_for_setup,
            fetch_target_domains=fetch_dokploy_target_domains_for_setup,
        )
    elif request.operation == "reconcile-compose-domain" and director_empty_domain:
        from control_plane.dokploy_testing_domain import setup_empty_lane_domain

        result = setup_empty_lane_domain(
            record_store=record_store, request=request, host=host, token=token
        )
    elif request.operation == "reconcile-compose-domain":
        result = _execute_dokploy_compose_domain_reconcile(
            record_store=record_store,
            request=request,
            host=host,
            token=token,
            apply_changes=apply_changes,
        )
    elif request.operation == "prune-compose-domain":
        result = _execute_dokploy_compose_domain_prune(
            record_store=record_store,
            request=request,
            host=host,
            token=token,
            apply_changes=apply_changes,
        )
    elif request.operation == "create-application":
        result = create_dokploy_application_target(
            record_store=record_store,
            host=host,
            token=token,
            context=request.context,
            instance=request.instance,
            target_name=request.target_name,
            project_id=request.project_id,
            project_name=request.project_name,
            project_description=request.project_description,
            environment_id=request.environment_id,
            environment_name=request.environment_name,
            environment_description=request.environment_description,
            server_id=request.server_id,
            app_name=request.app_name,
            application_description=request.description,
            source_git_ref=request.source_git_ref,
            healthcheck_path=request.healthcheck_path,
            domains=request.domains,
            deploy_timeout_seconds=request.deploy_timeout_seconds,
            expected_current_provider_target=request.expected_current_provider_target,
            source_label=CREATE_APPLICATION_SOURCE_LABEL,
            policies=_replaced_target_policies(record_store, request),
            apply=apply_changes,
            mutate_provider=application_mutate
            or (mutate_setup if disposable_checkpoint else mutate_dokploy_payload_for_target_setup),
            fetch_target_payload=fetch_setup
            if disposable_checkpoint
            else fetch_dokploy_target_payload_for_setup,
            required_context_owner=required_context_owner,
        )
    else:
        result = create_dokploy_compose_target(
            record_store=record_store,
            host=host,
            token=token,
            context=request.context,
            instance=request.instance,
            target_name=request.target_name,
            project_id=disposable_placement[0] if disposable_placement else request.project_id,
            project_name=request.project_name,
            project_description=request.project_description,
            environment_id=disposable_placement[1]
            if disposable_placement
            else request.environment_id,
            environment_name=request.environment_name,
            environment_description=request.environment_description,
            server_id=request.server_id,
            app_name=request.app_name,
            compose_description=request.description,
            source_git_ref=request.source_git_ref,
            source_type="git" if source_url else request.source_type,
            compose_path=request.compose_path,
            custom_git_url=source_url,
            custom_git_branch=request.custom_git_branch,
            expected_product_profile=source_profile,
            healthcheck_path=request.healthcheck_path,
            domains=request.domains,
            deploy_timeout_seconds=request.deploy_timeout_seconds,
            expected_current_provider_target=request.expected_current_provider_target,
            source_label=CREATE_COMPOSE_SOURCE_LABEL,
            apply=apply_changes,
            mutate_provider=compose_mutate
            or (mutate_setup if disposable_checkpoint else mutate_dokploy_payload_for_target_setup),
            fetch_target_payload=fetch_setup
            if disposable_checkpoint
            else fetch_dokploy_target_payload_for_setup,
            # Only the durable resource producer supplies recorded partial placement.
            resuming_create=bool(disposable_placement and any(disposable_placement)),
            required_context_owner=(source_profile.product, request.context)
            if source_profile
            else required_context_owner,
        )
    route_domain_ids = (
        list(result.route_domain_ids)
        if isinstance(result, DokployComposeDomainReconcileResult)
        else []
    )
    if apply_changes and request.operation == "create-compose" and request.runtime_port:
        pending_domain = ""
        try:
            for domain in request.domains:
                pending_domain = domain
                route_domain_ids.append(
                    dokploy_compose.ensure_compose_web_domain_route(
                        host=host,
                        token=token,
                        compose_id=result.target_id_record.target_id,
                        domain_host=domain,
                        runtime_port=request.runtime_port,
                    )
                )
        except Exception as error:
            # Compose creation and its records already completed, even if the route
            # failure is preflight-only. A new create would duplicate that effect.
            raise DokployComposeDomainPartialError(
                request=request,
                compose_id=result.target_id_record.target_id,
                completed_domain_ids=route_domain_ids,
                pending_domain=pending_domain,
                stage="route-create",
            ) from error
    setup_payload = dokploy_target_setup_result_payload(result)
    if request.expected_current_provider_target_fingerprint:
        provider_payload = setup_payload.get("provider_target_record")
        if isinstance(provider_payload, dict):
            provider_payload.pop("provider_evidence", None)
            provider_payload["comparison_fingerprint"] = (
                request.expected_current_provider_target_fingerprint
            )
    return {
        "mode": request.mode,
        "operation": request.operation,
        "context": request.context,
        "instance": request.instance,
        "applied": apply_changes,
        "route_domain_ids": route_domain_ids,
        "setup": setup_payload,
    }


def first_testing_replacement_lock_name(
    record_store: PostgresRecordStore, request: DokployTargetSetupEnvelope
) -> str | None:
    """The execution lock of the testing target a first setup would replace."""
    from control_plane.testing_event_deploy_recovery import testing_event_execution_lock_name
    from control_plane.workflows.generic_web_deploy_provider import (
        dokploy_generic_web_provider_target_key,
    )

    if request.mode != "apply" or request.expected_current_provider_target is None:
        return None
    try:
        current = record_store.read_provider_target_record(
            context_name=request.context, instance_name=request.instance
        )
    except FileNotFoundError:
        return None
    return testing_event_execution_lock_name(dokploy_generic_web_provider_target_key(current))


def _replaced_target_policies(
    record_store: PostgresRecordStore, request: DokployTargetSetupEnvelope
) -> DokployTargetPolicies | None:
    """Lane policies, including its hold, move with the lane to the replacement target."""
    if request.expected_current_provider_target is None:
        return None
    return record_store.read_dokploy_target_record(
        context_name=request.context, instance_name=request.instance
    ).policies


def ensure_dokploy_target_setup_context_is_not_historical(
    *,
    record_store: PostgresRecordStore,
    context: str,
) -> None:
    normalized_context = context.strip()
    historical_owners = sorted(
        profile.product
        for profile in record_store.list_product_profile_records()
        if normalized_context
        in {historical_context.strip() for historical_context in profile.historical_contexts}
    )
    if historical_owners:
        raise ValueError(
            "Dokploy target setup cannot write historical product context "
            f"{normalized_context}; owned as history by {', '.join(historical_owners)}."
        )


def _execute_dokploy_compose_domain_reconcile(
    *,
    record_store: PostgresRecordStore,
    request: DokployTargetSetupEnvelope,
    host: str,
    token: str,
    apply_changes: bool,
) -> DokployComposeDomainReconcileResult:
    try:
        target_record = record_store.read_dokploy_target_record(
            context_name=request.context,
            instance_name=request.instance,
        )
        target_id_record = record_store.read_dokploy_target_id_record(
            context_name=request.context,
            instance_name=request.instance,
        )
    except FileNotFoundError as error:
        raise ValueError(
            "Dokploy compose domain reconciliation requires tracked target records."
        ) from error
    if target_record.target_type != "compose":
        raise ValueError("Dokploy compose domain reconciliation requires a compose target.")
    runtime_port = request.runtime_port
    if runtime_port is None:
        raise ValueError("Dokploy compose domain reconciliation requires runtime_port.")
    requested_domains = tuple(dict.fromkeys(request.domains))
    route_domain_ids: list[str] = []
    existing_routes: list[DokployComposeDomainRoutePreview] = []
    if not apply_changes:
        provider_domains = fetch_dokploy_compose_domains_for_target_setup(
            host=host, token=token, compose_id=target_id_record.target_id
        )
        selected_hosts: set[str] = set()
        for route in provider_domains:
            route_host = str(route.get("host") or "").strip()
            if route_host not in requested_domains:
                continue
            if route_host not in selected_hosts and not str(route.get("domainId") or "").strip():
                raise ValueError("Selected compose domain route is missing domainId.")
            existing_routes.append(
                DokployComposeDomainRoutePreview.model_validate(
                    {
                        "host": route_host,
                        "domain_id": route.get("domainId"),
                        "path": route.get("path"),
                        "internal_path": route.get("internalPath"),
                        "service_name": route.get("serviceName"),
                        "port": route.get("port"),
                        "https": route.get("https"),
                        "certificate_type": route.get("certificateType"),
                        "strip_path": route.get("stripPath"),
                        "custom_cert_resolver": route.get("customCertResolver"),
                        "application_id": route.get("applicationId"),
                        "preview_deployment_id": route.get("previewDeploymentId"),
                        "selected_for_rewrite": route_host not in selected_hosts,
                    }
                )
            )
            selected_hosts.add(route_host)
    if apply_changes:
        pending_domain = ""
        stage = "route-reconcile"
        try:
            for domain in requested_domains:
                pending_domain = domain
                route_domain_ids.append(
                    dokploy_compose.ensure_compose_web_domain_route(
                        host=host,
                        token=token,
                        compose_id=target_id_record.target_id,
                        domain_host=domain,
                        runtime_port=runtime_port,
                    )
                )
            stage = "record-write"
            pending_domain = ""
            merged_domains = tuple(dict.fromkeys((*target_record.domains, *requested_domains)))
            if merged_domains != target_record.domains:
                target_record = target_record.model_copy(
                    update={
                        "domains": merged_domains,
                        "updated_at": utc_now_timestamp(),
                        "source_label": "service:dokploy-targets:setup:reconcile-compose-domain",
                    }
                )
                record_store.write_dokploy_target_record(target_record)
        except Exception as error:
            if not route_domain_ids and isinstance(
                error, dokploy_compose.DokployComposeDomainRoutePreflightError
            ):
                raise
            raise DokployComposeDomainPartialError(
                request=request,
                compose_id=target_id_record.target_id,
                completed_domain_ids=route_domain_ids,
                pending_domain=pending_domain,
                stage=stage,
            ) from error
    return DokployComposeDomainReconcileResult(
        applied=apply_changes,
        target_record=target_record,
        target_id_record=target_id_record,
        domains=requested_domains,
        runtime_port=runtime_port,
        route_domain_ids=tuple(route_domain_ids),
        existing_routes=tuple(existing_routes),
        warnings=()
        if apply_changes
        else ("dry run only; Dokploy compose domain routes were not reconciled",),
    )


def _execute_dokploy_compose_domain_prune(
    *,
    record_store: PostgresRecordStore,
    request: DokployTargetSetupEnvelope,
    host: str,
    token: str,
    apply_changes: bool,
) -> DokployComposeDomainPruneResult:
    try:
        target_record = record_store.read_dokploy_target_record(
            context_name=request.context,
            instance_name=request.instance,
        )
        target_id_record = record_store.read_dokploy_target_id_record(
            context_name=request.context,
            instance_name=request.instance,
        )
    except FileNotFoundError as error:
        raise ValueError("Dokploy compose domain prune requires tracked target records.") from error
    if target_record.target_type != "compose":
        raise ValueError("Dokploy compose domain prune requires a compose target.")

    requested_domains = tuple(dict.fromkeys(request.domains))
    provider_domains = fetch_dokploy_compose_domains_for_target_setup(
        host=host,
        token=token,
        compose_id=target_id_record.target_id,
    )
    domains_by_host: dict[str, list[str]] = {domain: [] for domain in requested_domains}
    for provider_domain in provider_domains:
        matching_host = next(
            (
                domain
                for domain in requested_domains
                if _dokploy_domain_matches_tracked_compose_web_route(
                    provider_domain=provider_domain,
                    compose_id=target_id_record.target_id,
                    domain_host=domain,
                )
            ),
            "",
        )
        if not matching_host:
            continue
        domain_id = str(provider_domain.get("domainId") or "").strip()
        if not domain_id:
            raise ValueError(f"Dokploy domain {matching_host} is missing domainId.")
        domains_by_host[matching_host].append(domain_id)

    matched_domain_ids = tuple(
        domain_id for domain in requested_domains for domain_id in domains_by_host.get(domain, ())
    )
    missing_domains = tuple(
        domain for domain in requested_domains if not domains_by_host.get(domain)
    )
    deleted_domain_ids: list[str] = []
    if apply_changes:
        pending_domain = ""
        stage = "route-prune"
        try:
            for domain_id in matched_domain_ids:
                pending_domain = domain_id
                delete_dokploy_domain_for_target_setup(host=host, token=token, domain_id=domain_id)
                deleted_domain_ids.append(domain_id)
            stage = "record-write"
            pending_domain = ""
            remaining_domains = tuple(
                domain for domain in target_record.domains if domain not in requested_domains
            )
            if remaining_domains != target_record.domains:
                target_record = target_record.model_copy(
                    update={
                        "domains": remaining_domains,
                        "updated_at": utc_now_timestamp(),
                        "source_label": "service:dokploy-targets:setup:prune-compose-domain",
                    }
                )
                record_store.write_dokploy_target_record(target_record)
        except Exception as error:
            if not matched_domain_ids:
                raise
            raise DokployComposeDomainPartialError(
                request=request,
                compose_id=target_id_record.target_id,
                completed_domain_ids=deleted_domain_ids,
                pending_domain=pending_domain,
                stage=stage,
            ) from error

    warnings: list[str] = []
    if not apply_changes:
        warnings.append("dry run only; Dokploy compose domain routes were not pruned")
    if missing_domains:
        warnings.append(
            "requested domains were not present on the tracked compose target: "
            + ", ".join(missing_domains)
        )
    return DokployComposeDomainPruneResult(
        applied=apply_changes,
        target_record=target_record,
        target_id_record=target_id_record,
        domains=requested_domains,
        matched_domain_ids=matched_domain_ids,
        deleted_domain_ids=tuple(deleted_domain_ids),
        missing_domains=missing_domains,
        warnings=tuple(warnings),
    )
