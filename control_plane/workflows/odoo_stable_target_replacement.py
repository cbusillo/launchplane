from __future__ import annotations
import hashlib
from control_plane.contracts.release_review import ReleaseReviewDecisionRecord

from control_plane.odoo_first_empty_inputs import (
    QualifiedFirstEmptyInputs,
    qualify_first_empty_storage,
)

import base64
import re
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4
from typing import Literal, Protocol, cast
from control_plane.storage.postgres import PostgresRecordStore
from control_plane.testing_serving_copy import (
    published_testing_copy,
    render_maintained_testing_copy,
    omitted_maintenance_keys,
    resolve_testing_maintenance_environment,
    require_maintained_local_credentials,
)

import click
from pydantic import BaseModel, ConfigDict, Field

from control_plane.integration_readback import web_held_until_integration_readback
from control_plane.odoo_testing_restore import (
    FreshOdooTestingGeneration,
    read_current_testing_generation,
    generation_snapshot_matches,
    fresh_testing_authority_sha256,
    fresh_testing_mode_refusal,
    preflight_fresh_testing_intent,
    fresh_testing_override_record,
)
from control_plane.odoo_testing_native_source import (
    native_testing_source_authority,
    resolve_native_testing_source,
    recorded_native_testing_capture,
)
from control_plane import odoo_instance_overrides as control_plane_odoo_instance_overrides
from control_plane.odoo_secret_references import ConfigParameterSecretReferenceError
from control_plane import live_target_runtime as control_plane_live_target_runtime
from control_plane import release_tuples as control_plane_release_tuples
from control_plane import runtime_environments as control_plane_runtime_environments
from control_plane import secrets as control_plane_secrets
from control_plane.contracts.artifact_identity import (
    ArtifactIdentityManifest,
    artifact_manifest_matches_image_repository,
)
from control_plane.durable_operation_authorization import DurableOperationAuthorizationDeniedError
from control_plane.contracts.odoo_website_settings import OdooWebsiteSettingsIntent
from control_plane.runtime_platform_credentials import PlatformCredentialRefusedError
from control_plane.contracts.backup_gate_record import BackupGateRecord
from control_plane.contracts.deployment_record import DeploymentRecord, ResolvedTargetEvidence
from control_plane.contracts.promotion_record import RecordFailure
from control_plane.contracts.dokploy_target_id_record import DokployTargetIdRecord
from control_plane.contracts.dokploy_target_record import DokployTargetRecord
from control_plane.contracts.public_hosts import resolve_public_base_url
from control_plane.contracts.environment_inventory import EnvironmentInventory
from control_plane.contracts.odoo_instance_override_record import OdooInstanceOverrideRecord
from control_plane.contracts.odoo_instance_override_record import OdooOverrideApplyPhase
from control_plane.contracts.odoo_stable_target_replacement_operation import (
    safe_error_detail_keys,
)
from control_plane.contracts.odoo_target_replacement_failures import (
    TESTING_DRILL_DATABASE_KEY,
    OdooFreshTestingIntentRefusedError,
    DEPLOY_FAILED_CODE,
    OdooProviderEffectUncertainError,
    OdooProviderSafetyRefusedError,
    deploy_blocked_code,
    deploy_blocked_code_for_runtime_error,
    deploy_failure_description,
)
from control_plane.contracts.provider_schedule import ScheduleMaterializationTooLarge
from control_plane.contracts.odoo_runtime_environment import (
    LAUNCHPLANE_REQUIRED_ODOO_ADDON_PATHS,
    merge_required_odoo_addons_path,
)
from control_plane.contracts.product_profile_record import (
    LaunchplaneProductProfileRecord,
    ProductLaneProfile,
)
from control_plane.contracts.promotion_record import HealthcheckEvidence, PostDeployUpdateEvidence
from control_plane.contracts.release_tuple_record import ReleaseTupleRecord
from control_plane.contracts.runtime_identity import (
    COMPOSE_IMAGE_REFERENCE_ENV_KEYS,
    RuntimeIdentity,
    runtime_identity_env,
    parse_runtime_identity_payload,
)
from control_plane.contracts.runtime_environment_record import RuntimeEnvironmentRecord
from control_plane.contracts.testing_publication import TestingPublicationRecord
from control_plane.contracts.odoo_post_deploy_payload import (
    ODOO_INSTANCE_OVERRIDES_PAYLOAD_ENV_KEY,
    OdooPostDeployPayload,
)
from control_plane.runtime_setting_removal import printable_key
from control_plane.contracts.ship_request import ShipRequest
from control_plane.contracts.odoo_stable_target_replacement import (
    LAUNCHPLANE_REQUIRED_ODOO_MODULES,
    OdooStableTargetReplacementApplyRequest,
    OdooStableTargetReplacementApplyResult,
    OdooStableTargetReplacementRequest,
    OdooTargetReplacementPlanBlockerCode,
    ODOO_VERSION_ENV_KEY,
    apply_artifact_odoo_version,
    artifact_odoo_version,
    merge_odoo_install_modules,
    missing_required_odoo_modules_from_artifact,
)
from control_plane.workflows.odoo_backup_proof import (
    read_odoo_backup_restore_proof,
)
from control_plane.workflows.odoo_prod_backup_gate import (
    OdooProdBackupGateRequest,
    OdooProdBackupVerificationRequest,
    execute_odoo_prod_backup_gate,
    execute_odoo_prod_backup_verification,
    odoo_backup_paths_from_runtime,
)
from control_plane.workflows.inventory import build_environment_inventory
from control_plane.workflows.odoo_post_deploy import OdooPostDeployRequest, execute_odoo_post_deploy
from control_plane.workflows.odoo_verification import (
    OdooVerificationEvidence,
    resolve_odoo_health_url,
    verify_odoo_stable_readiness,
)
from control_plane.workflows.runtime_identity_health import (
    RuntimeIdentityHealthcheckError,
    healthcheck_evidence_with_runtime_identity,
    wait_for_runtime_identity_healthcheck_with_retry,
)
from control_plane.runtime_key_safety import RuntimeKeySafetyPolicyReadStore
from control_plane.workflows.ship import (
    build_deployment_record,
    generate_deployment_record_id,
    utc_now_timestamp,
)
from control_plane.dokploy import api as dokploy_api
from control_plane.lane_movement import (
    LaneBuild,
    LaneMovementRefused,
    require_forward_build,
    require_forward_lane_build,
)
from control_plane.dokploy import source as dokploy_source
from control_plane.dokploy import compose as dokploy_compose
from control_plane.dokploy import post_deploy as dokploy_post_deploy
from control_plane.dokploy.api import JsonObject, JsonValue


# The checkpoint immediately before a replacement first writes to the provider.
TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE = "target_replacement_raw_source"
TARGET_REPLACEMENT_DESTRUCTIVE_RESTORE = "target_replacement_destructive_restore"


class OdooTargetReplacementStageError(OdooProviderSafetyRefusedError):
    """A check or step outside the driver's recorded results failed.

    ``code`` names it so the operation record says where the deploy stopped;
    the message, which can carry provider text, stays out of the code.
    """

    def __init__(self, code: str, message: str, detail_keys: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.code = code
        # Env-key names the failure is about; names only, never values.
        self.detail_keys = safe_error_detail_keys(detail_keys)


@contextmanager
def _failure_stage(code: str) -> Iterator[None]:
    try:
        yield
    except click.ClickException as error:
        if isinstance(getattr(error, "code", None), str):
            # Already coded, such as an authorization denial: keep its own code.
            raise
        raise OdooTargetReplacementStageError(code, str(error)) from error


class OdooStableTargetReplacementStore(
    RuntimeKeySafetyPolicyReadStore, control_plane_secrets.SecretBindingSelectionStore, Protocol
):
    def read_backup_gate_record(self, record_id: str) -> BackupGateRecord: ...

    def write_backup_gate_record(self, record: BackupGateRecord) -> object: ...

    def read_product_profile_record(self, product: str) -> LaunchplaneProductProfileRecord: ...

    def read_dokploy_target_record(
        self, *, context_name: str, instance_name: str
    ) -> DokployTargetRecord: ...

    def read_dokploy_target_id_record(
        self, *, context_name: str, instance_name: str
    ) -> DokployTargetIdRecord: ...

    def read_environment_inventory(
        self, *, context_name: str, instance_name: str
    ) -> EnvironmentInventory: ...

    def read_artifact_manifest(self, artifact_id: str) -> ArtifactIdentityManifest: ...

    def read_odoo_instance_override_record(
        self, *, context_name: str, instance_name: str
    ) -> OdooInstanceOverrideRecord: ...

    def list_runtime_environment_records(
        self, *, context_name: str = "", instance_name: str = ""
    ) -> tuple[RuntimeEnvironmentRecord, ...]: ...

    def write_deployment_record(self, record: DeploymentRecord) -> object: ...

    def write_environment_inventory(self, record: EnvironmentInventory) -> object: ...

    def write_odoo_instance_override_record(
        self,
        record: OdooInstanceOverrideRecord,
        *,
        expected_record: OdooInstanceOverrideRecord | None = None,
    ) -> object: ...

    def write_release_tuple_record(self, record: ReleaseTupleRecord) -> object: ...


DokployRequest = Callable[..., JsonValue]
DokployConfigReader = Callable[..., tuple[str, str]]
ODOO_STABLE_TARGET_REPLACEMENT_VERIFY_RETRY_INTERVAL_SECONDS = 5
ODOO_ADDONS_PATH_ENV_KEY = "ODOO_ADDONS_PATH"
ODOO_INSTALL_MODULES_ENV_KEY = "ODOO_INSTALL_MODULES"
ODOO_REQUIRED_VOLUME_ENV_KEYS = ("ODOO_DATA_VOLUME", "ODOO_LOG_VOLUME", "ODOO_DB_VOLUME")
ODOO_OVERRIDE_READ_MAX_KEYS = 256
ODOO_OVERRIDE_READ_MAX_BYTES = 262144
# Legacy provider values this driver drops, so they are not leftovers to record.
ODOO_DISCARDED_LEGACY_PROVIDER_ENV = {"ODOO_WEB_COMMAND": "/odoo/odoo-bin"}
ODOO_REPLACEMENT_DRIVER_ENV_KEYS = {
    "PLATFORM_CONTEXT",
    "PLATFORM_INSTANCE",
    *COMPOSE_IMAGE_REFERENCE_ENV_KEYS,
    "LAUNCHPLANE_RUNTIME_IDENTITY_JSON",
    "LAUNCHPLANE_DEPLOYMENT_RECORD_ID",
    "LAUNCHPLANE_ARTIFACT_ID",
    "LAUNCHPLANE_SOURCE_GIT_REF",
    *dokploy_post_deploy.ODOO_RUNTIME_OVERRIDE_TARGET_ENV_KEYS,
}


def _upstream_restore_blockers(
    *,
    current_env: dict[str, str],
    resolved_runtime_values: dict[str, str],
    declared_runtime_keys: set[str],
    retired_provider_keys: set[str],
) -> tuple[tuple[OdooTargetReplacementPlanBlockerCode, str, tuple[str, ...]], ...]:
    """Each upstream-restore blocker as its stable code, its human message and the
    env-key names it is about.

    An upstream restore copies a production database, so its source settings and
    any configured migration options must be declared on the lane, not merely stored.
    """
    configured_keys = (current_env.keys() | resolved_runtime_values.keys()) - retired_provider_keys
    required_declarations: set[str] = set(
        dokploy_post_deploy.ODOO_UPSTREAM_RESTORE_WORKFLOW_ENV_KEYS
    )
    required_declarations.update(
        configured_keys
        & {
            "ODOO_FILESTORE_PATH",
            "OPENUPGRADE_ENABLED",
            "OPENUPGRADE_TARGET_VERSION",
            "OPENUPGRADE_SCRIPTS_PATH",
            "OPENUPGRADE_SKIP_UPDATE_ADDONS",
        }
    )
    undeclared_keys = sorted(
        required_declarations - declared_runtime_keys - ODOO_REPLACEMENT_DRIVER_ENV_KEYS
    )
    blockers: list[tuple[OdooTargetReplacementPlanBlockerCode, str, tuple[str, ...]]] = []
    if undeclared_keys:
        blockers.append(
            (
                "runtime_keys_undeclared",
                "Odoo upstream restore requires product-profile declarations for env key(s): "
                + ", ".join(undeclared_keys)
                + ". Repair the lane's expected configuration before replacement.",
                tuple(undeclared_keys),
            )
        )
    application_env = {
        key: value
        for key, value in (current_env | resolved_runtime_values).items()
        if key in declared_runtime_keys
    }
    try:
        dokploy_post_deploy.resolve_upstream_restore_workflow_environment(
            desired_env_map=application_env
        )
    except click.ClickException as error:
        # This validator reports fixed schema keys only, never their values.
        blockers.append(("upstream_restore_environment_invalid", str(error), ()))
    return tuple(blockers)


def _provider_only_keys(
    *, current_env: Mapping[str, str], application_keys: set[str], retired_keys: set[str]
) -> set[str]:
    """Well-formed provider env keys that no Launchplane record for the lane supplies.

    Replacement rebuilds the provider env, so such a key would be lost silently; it
    must be recorded for the site or retired first. Malformed multiline fragments
    are left out: they are discarded, and their parsed names can contain secrets.
    """
    return {
        key
        for key in current_env.keys()
        - application_keys
        - ODOO_REPLACEMENT_DRIVER_ENV_KEYS
        - retired_keys
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
        and ODOO_DISCARDED_LEGACY_PROVIDER_ENV.get(key) != current_env[key].strip()
    }


def _site_runtime_key_names(
    *,
    record_store: OdooStableTargetReplacementStore,
    context: str,
    instance: str,
) -> set[str]:
    names: set[str] = set()
    definition = (
        control_plane_runtime_environments.load_optional_runtime_environment_definition_from_store(
            record_store=record_store
        )
    )
    context_definition = definition.contexts.get(context) if definition is not None else None
    if context_definition is not None:
        names.update(context_definition.shared_env)
        instance_definition = context_definition.instances.get(instance)
        if instance_definition is not None:
            names.update(instance_definition.env)
    names.update(
        control_plane_secrets.resolve_effective_secret_bindings_from_store(
            record_store=record_store,
            integration=control_plane_secrets.RUNTIME_ENVIRONMENT_SECRET_INTEGRATION,
            context_name=context,
            instance_name=instance,
            scopes=control_plane_runtime_environments.site_secret_scopes(instance),
        )
    )
    return names


class OdooStableTargetRuntimeSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_type: str
    target_id: str
    target_name: str
    project_name: str = ""
    source_type: str = ""
    compose_path: str = ""
    compose_file_sha256: str = ""
    compose_matches_generated: bool | None = None
    override_environment_keys: tuple[str, ...] | None = None
    domain_hosts: tuple[str, ...] = ()
    latest_deployment_status: str = ""
    latest_deployment_id: str = ""
    env_keys: tuple[str, ...] = ()
    required_volume_keys_present: tuple[str, ...] = ()
    required_volume_keys_missing: tuple[str, ...] = ()
    live_volume_values: dict[str, str] = Field(default_factory=dict)
    runtime_identity_present: bool = False
    runtime_identity_deployment_record_id: str = ""


class OdooStableTargetReplacementStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_id: str
    status: Literal["ready", "blocked", "manual"]
    message: str


class OdooStableTargetReplacementPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_status: Literal["ready", "blocked"]
    product: str
    context: str
    instance: str
    strategy: Literal["recreate-in-place", "replace-and-cutover"]
    target_record_found: bool
    target_id_record_found: bool
    inventory_found: bool
    current_target: OdooStableTargetRuntimeSnapshot | None = None
    expected_next_target_name: str
    expected_domain_hosts: tuple[str, ...] = ()
    base_url: str = ""
    expected_artifact_id: str = ""
    expected_source_git_ref: str = ""
    allow_empty_data: bool = False
    data_source_mode: Literal[
        "existing", "empty", "upstream_restore", "production_restore", "migrated_restore"
    ] = "existing"
    approval_issue_url: str = ""
    destructive_backup_required: bool = False
    retired_provider_keys: tuple[str, ...] = ()
    # Names of the settings the replacement would give the app, from the site's
    # records and the provider env; never values.
    delivered_runtime_keys: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()
    # One stable code per blocker, in the same order as ``blockers``.
    blocker_codes: tuple[str, ...] = ()
    # Env-key names a key-list blocker is about, by blocker code.
    blocker_keys: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    steps: tuple[OdooStableTargetReplacementStep, ...] = ()


class _ApplyResultBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product: str
    context: str
    instance: str
    deployment_record_id: str
    target_id: str
    target_name: str
    artifact_id: str
    image_reference: str

    def result(
        self,
        *,
        deploy_status: Literal["pass", "fail"],
        release_tuple_id: str = "",
        post_deploy_status: Literal["pass", "fail", "skipped"] = "skipped",
        post_deploy_result: object | None = None,
        health_status: Literal["pass", "fail", "skipped"] = "skipped",
        canonical_status: Literal["pass", "fail", "skipped"] = "skipped",
        logo_status: Literal["pass", "fail", "skipped"] = "skipped",
        health_url: str = "",
        canonical_url: str = "",
        logo_urls: tuple[str, ...] = (),
        verification_evidence: OdooVerificationEvidence | None = None,
        runtime_identity_injected: bool = False,
        runtime_source: dict[str, str] | None = None,
        error_message: str = "",
        error_code: str = "",
        error_detail_keys: tuple[str, ...] = (),
    ) -> OdooStableTargetReplacementApplyResult:
        post_deploy_payload = post_deploy_result
        return OdooStableTargetReplacementApplyResult(
            product=self.product,
            context=self.context,
            instance=self.instance,
            strategy="recreate-in-place",
            deployment_record_id=self.deployment_record_id,
            release_tuple_id=release_tuple_id,
            deploy_status=deploy_status,
            post_deploy_status=post_deploy_status,
            post_deploy_override_status=getattr(post_deploy_payload, "override_status", "skipped"),
            post_deploy_override_record_found=bool(
                getattr(post_deploy_payload, "override_record_found", False)
            ),
            post_deploy_override_payload_rendered=bool(
                getattr(post_deploy_payload, "override_payload_rendered", False)
            ),
            post_deploy_override_count=int(getattr(post_deploy_payload, "override_count", 0) or 0),
            post_deploy_website_bootstrap_included=bool(
                getattr(post_deploy_payload, "website_bootstrap_included", False)
            ),
            post_deploy_override_evidence=dict(
                getattr(post_deploy_payload, "override_evidence", {}) or {}
            ),
            health_status=health_status,
            canonical_status=canonical_status,
            logo_status=logo_status,
            health_url=health_url,
            canonical_url=canonical_url,
            logo_urls=logo_urls,
            verification_evidence=verification_evidence or OdooVerificationEvidence(),
            runtime_identity_injected=runtime_identity_injected,
            target_id=self.target_id,
            target_name=self.target_name,
            artifact_id=self.artifact_id,
            image_reference=self.image_reference,
            runtime_source=runtime_source or {},
            error_message=error_message,
            error_code=error_code,
            error_detail_keys=safe_error_detail_keys(error_detail_keys),
        )


def _read_lane(*, profile: LaunchplaneProductProfileRecord, instance: str) -> ProductLaneProfile:
    matching_lanes = tuple(lane for lane in profile.lanes if lane.instance == instance)
    if len(matching_lanes) == 1:
        return matching_lanes[0]
    if len(matching_lanes) > 1:
        raise click.ClickException(
            f"Product {profile.product!r} has multiple stable lanes for instance {instance!r}."
        )
    raise click.ClickException(
        f"Product {profile.product!r} has no stable lane for instance {instance!r}."
    )


def _read_optional(call: Callable[[], object]) -> object | None:
    try:
        return call()
    except FileNotFoundError:
        return None


def _raw_compose_route_evidence(
    *,
    compose_file: str,
    domain_hosts: tuple[str, ...],
) -> dict[str, str]:
    evidence: dict[str, str] = {
        "compose_sha256": dokploy_compose.compose_file_sha256(compose_file),
        "domain_hosts": ",".join(domain_hosts),
        "traefik_router_label_count": str(compose_file.count("traefik.http.routers.")),
        "traefik_service_label_count": str(compose_file.count("traefik.http.services.")),
        "traefik_enable_label_present": "true"
        if "traefik.enable=true" in compose_file
        else "false",
        "dokploy_network_label_present": "true"
        if "traefik.docker.network=dokploy-network" in compose_file
        else "false",
    }
    for raw_domain_host in domain_hosts:
        domain_host = raw_domain_host.strip().lower()
        if not domain_host:
            continue
        route_name = dokploy_compose._traefik_route_name(domain_host=domain_host)
        evidence[f"domain_{domain_host}_http_rule_present"] = (
            "true"
            if f"traefik.http.routers.{route_name}-web.rule=Host(`{domain_host}`)" in compose_file
            else "false"
        )
        evidence[f"domain_{domain_host}_https_rule_present"] = (
            "true"
            if f"traefik.http.routers.{route_name}-websecure.rule=Host(`{domain_host}`)"
            in compose_file
            else "false"
        )
    return evidence


def _runtime_source_value(value: object) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return ""
    return str(value)


def _dokploy_domain_route_evidence(
    *,
    raw_domains: JsonValue,
    expected_domain_hosts: tuple[str, ...],
    runtime_port: int,
) -> dict[str, str]:
    domains = _collect_json_objects(raw_domains)
    evidence: dict[str, str] = {
        "domain_record_count": str(len(domains)),
        "domain_hosts": ",".join(
            sorted(
                str(domain.get("host") or "").strip() for domain in domains if domain.get("host")
            )
        ),
    }
    for raw_domain_host in expected_domain_hosts:
        domain_host = raw_domain_host.strip().lower()
        if not domain_host:
            continue
        matching_domain = next(
            (
                domain
                for domain in domains
                if str(domain.get("host") or "").strip().lower() == domain_host
            ),
            None,
        )
        prefix = f"domain_{domain_host}"
        evidence[f"{prefix}_record_present"] = "true" if matching_domain else "false"
        if matching_domain is None:
            continue
        evidence[f"{prefix}_domain_id_present"] = (
            "true" if str(matching_domain.get("domainId") or "").strip() else "false"
        )
        evidence[f"{prefix}_service_name"] = _runtime_source_value(
            matching_domain.get("serviceName")
        )
        evidence[f"{prefix}_port"] = _runtime_source_value(matching_domain.get("port"))
        evidence[f"{prefix}_port_matches_runtime"] = (
            "true"
            if _runtime_source_value(matching_domain.get("port")) == str(runtime_port)
            else "false"
        )
        evidence[f"{prefix}_https"] = _runtime_source_value(matching_domain.get("https"))
        evidence[f"{prefix}_certificate_type"] = _runtime_source_value(
            matching_domain.get("certificateType")
        )
        evidence[f"{prefix}_domain_type"] = _runtime_source_value(matching_domain.get("domainType"))
        evidence[f"{prefix}_path"] = _runtime_source_value(matching_domain.get("path"))
        evidence[f"{prefix}_internal_path"] = _runtime_source_value(
            matching_domain.get("internalPath")
        )
        evidence[f"{prefix}_strip_path"] = _runtime_source_value(matching_domain.get("stripPath"))
        evidence[f"{prefix}_unique_config_key_present"] = (
            "true" if _runtime_source_value(matching_domain.get("uniqueConfigKey")) else "false"
        )
    return evidence


def _dokploy_compose_metadata_evidence(target_payload: JsonObject) -> dict[str, str]:
    deployments = _collect_json_objects(target_payload.get("deployments"))
    latest_deployment = dokploy_api._latest_deployment_from_list(deployments)
    evidence: dict[str, str] = {
        "compose_app_name": _runtime_source_value(target_payload.get("appName")),
        "compose_status": _runtime_source_value(target_payload.get("composeStatus")),
        "compose_type": _runtime_source_value(target_payload.get("composeType")),
        "compose_source_type": _runtime_source_value(target_payload.get("sourceType")),
        "compose_server_id_present": "true"
        if _runtime_source_value(target_payload.get("serverId"))
        else "false",
        "compose_isolated_deployment": _runtime_source_value(
            target_payload.get("isolatedDeployment")
        ),
        "compose_randomize": _runtime_source_value(target_payload.get("randomize")),
        "deployment_record_count": str(len(deployments)),
    }
    if latest_deployment is not None:
        evidence.update(
            {
                "latest_deployment_key": dokploy_api.deployment_key(latest_deployment),
                "latest_deployment_status": _runtime_source_value(latest_deployment.get("status")),
                "latest_deployment_title": _runtime_source_value(latest_deployment.get("title")),
                "latest_deployment_created_at": _runtime_source_value(
                    latest_deployment.get("createdAt") or latest_deployment.get("created_at")
                ),
                "latest_deployment_finished_at": _runtime_source_value(
                    latest_deployment.get("finishedAt") or latest_deployment.get("finished_at")
                ),
            }
        )
    return evidence


def _container_name(container: JsonObject) -> str:
    return _runtime_source_value(
        container.get("name") or container.get("Name") or container.get("Names")
    )


def _container_id(container: JsonObject) -> str:
    return _runtime_source_value(
        container.get("containerId") or container.get("id") or container.get("Id")
    )


def _web_container_for_app(*, containers_payload: JsonValue, app_name: str) -> JsonObject | None:
    containers = _collect_json_objects(containers_payload)
    if not app_name.strip():
        return None
    matching = [container for container in containers if app_name in _container_name(container)]
    if not matching:
        return None
    web_suffixes = ("-web-1", "_web_1", "-web", "_web")
    return next(
        (
            container
            for container in matching
            if any(_container_name(container).endswith(suffix) for suffix in web_suffixes)
        ),
        matching[0],
    )


def _container_config_labels(config_payload: JsonValue) -> dict[str, str]:
    config = dokploy_api.as_json_object(config_payload)
    if config is None:
        return {}
    current: object = config
    for key_name in ("Config", "Labels"):
        if not isinstance(current, dict):
            current = None
            break
        current = current.get(key_name)
    if not isinstance(current, dict):
        return {}
    return {str(key): str(value) for key, value in current.items()}


def _container_config_network_names(config_payload: JsonValue) -> tuple[str, ...]:
    config = dokploy_api.as_json_object(config_payload)
    if config is None:
        return ()
    current: object = config
    for key_name in ("NetworkSettings", "Networks"):
        if not isinstance(current, dict):
            current = None
            break
        current = current.get(key_name)
    if not isinstance(current, dict):
        return ()
    return tuple(sorted(str(key) for key in current))


def _dokploy_container_route_evidence(
    *,
    containers_payload: JsonValue,
    config_payload: JsonValue | None,
    app_name: str,
    server_id: str,
    expected_domain_hosts: tuple[str, ...],
) -> dict[str, str]:
    containers = _collect_json_objects(containers_payload)
    app_containers = [
        container for container in containers if app_name in _container_name(container)
    ]
    web_container = _web_container_for_app(
        containers_payload=containers_payload,
        app_name=app_name,
    )
    labels = _container_config_labels(config_payload) if config_payload is not None else {}
    network_names = (
        _container_config_network_names(config_payload) if config_payload is not None else ()
    )
    evidence: dict[str, str] = {
        "container_app_name": app_name,
        "container_server_id_present": "true" if server_id else "false",
        "container_match_count": str(len(app_containers)),
        "container_web_found": "true" if web_container is not None else "false",
        "container_web_id_present": "true"
        if web_container and _container_id(web_container)
        else "false",
        "container_web_name": _container_name(web_container or {}),
        "container_web_state": _runtime_source_value(
            (web_container or {}).get("state") or (web_container or {}).get("State")
        ),
        "container_web_status": _runtime_source_value(
            (web_container or {}).get("status") or (web_container or {}).get("Status")
        ),
        "container_config_present": "true" if config_payload is not None else "false",
        "container_label_count": str(len(labels)),
        "container_traefik_label_count": str(
            len([key for key in labels if key.startswith("traefik.")])
        ),
        "container_traefik_enable": labels.get("traefik.enable", ""),
        "container_traefik_network": labels.get("traefik.docker.network", ""),
        "container_networks": ",".join(network_names),
        "container_has_dokploy_network": "true" if "dokploy-network" in network_names else "false",
    }
    label_items = tuple(labels.items())
    for raw_domain_host in expected_domain_hosts:
        domain_host = raw_domain_host.strip().lower()
        if not domain_host:
            continue
        route_name = dokploy_compose._traefik_route_name(domain_host=domain_host)
        prefix = f"container_domain_{domain_host}"
        evidence[f"{prefix}_http_rule_present"] = (
            "true"
            if labels.get(f"traefik.http.routers.{route_name}-web.rule") == f"Host(`{domain_host}`)"
            else "false"
        )
        evidence[f"{prefix}_https_rule_present"] = (
            "true"
            if labels.get(f"traefik.http.routers.{route_name}-websecure.rule")
            == f"Host(`{domain_host}`)"
            else "false"
        )
        evidence[f"{prefix}_any_host_rule_present"] = (
            "true"
            if any(f"Host(`{domain_host}`)" == value for _key, value in label_items)
            else "false"
        )
    return evidence


def _collect_json_objects(raw_items: JsonValue | None) -> list[JsonObject]:
    if not isinstance(raw_items, list):
        return []
    return [
        item_as_object
        for raw_item in raw_items
        if (item_as_object := dokploy_api.as_json_object(raw_item)) is not None
    ]


def _domain_hosts_from_payload(raw_domains: JsonValue) -> tuple[str, ...]:
    if not isinstance(raw_domains, list):
        return ()
    hosts: list[str] = []
    for raw_domain in raw_domains:
        domain = dokploy_api.as_json_object(raw_domain)
        if domain is None:
            continue
        host = str(domain.get("host") or "").strip()
        if host:
            hosts.append(host)
    return tuple(sorted(hosts))


def _domains_for_target(
    *,
    host: str,
    token: str,
    target_type: str,
    target_id: str,
    request: DokployRequest,
) -> tuple[str, ...]:
    if target_type == "compose":
        return _domain_hosts_from_payload(
            request(
                host=host,
                token=token,
                path="/api/domain.byComposeId",
                query={"composeId": target_id},
            )
        )
    if target_type == "application":
        return _domain_hosts_from_payload(
            request(
                host=host,
                token=token,
                path="/api/domain.byApplicationId",
                query={"applicationId": target_id},
            )
        )
    return ()


def _deployment_value(deployment: JsonObject | None, *keys: str) -> str:
    if deployment is None:
        return ""
    for key in keys:
        value = str(deployment.get(key) or "").strip()
        if value:
            return value
    return ""


def _runtime_identity_map(env_map: Mapping[str, str]) -> dict[str, str]:
    raw_identity = env_map.get("LAUNCHPLANE_RUNTIME_IDENTITY_JSON", "").strip()
    if not raw_identity:
        return {}
    try:
        import json

        payload = json.loads(raw_identity)
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    return {str(key): str(value) for key, value in payload.items() if value is not None}


def _artifact_image_reference(manifest: ArtifactIdentityManifest) -> str:
    return f"{manifest.image.repository}@{manifest.image.digest}"


def _target_base_url(
    *, lane: ProductLaneProfile, domains: tuple[str, ...], public_hosts: tuple[str, ...] = ()
) -> str:
    public_base_url = resolve_public_base_url(instance=lane.instance, public_hosts=public_hosts)
    if public_base_url:
        return public_base_url
    if lane.base_url.strip():
        return lane.base_url.strip().rstrip("/")
    if domains:
        return f"https://{domains[0].strip()}".rstrip("/")
    return ""


def _target_origin_base_url(
    *, lane: ProductLaneProfile, domains: tuple[str, ...], public_hosts: tuple[str, ...] = ()
) -> str:
    origin_lane = (
        lane.model_copy(update={"base_url": ""})
        if public_hosts and lane.instance == "prod"
        else lane
    )
    return _target_base_url(lane=origin_lane, domains=domains)


def _target_health_url(
    *,
    profile: LaunchplaneProductProfileRecord,
    lane: ProductLaneProfile,
    domains: tuple[str, ...],
    public_hosts: tuple[str, ...] = (),
) -> str:
    base_url = _target_origin_base_url(lane=lane, domains=domains, public_hosts=public_hosts)
    return resolve_odoo_health_url(
        base_url=base_url,
        lane_health_url=lane.health_url,
        profile_health_path=profile.health_path,
    )


def _read_odoo_instance_override_record(
    *, record_store: OdooStableTargetReplacementStore, context: str, instance: str
) -> OdooInstanceOverrideRecord | None:
    try:
        return record_store.read_odoo_instance_override_record(
            context_name=context,
            instance_name=instance,
        )
    except FileNotFoundError:
        return None


def _record_with_target_replacement_canonical(
    *,
    record: OdooInstanceOverrideRecord | None,
    canonical_url: str,
    updated_at: str,
) -> OdooInstanceOverrideRecord | None:
    normalized_canonical_url = canonical_url.strip().rstrip("/")
    if record is None or record.website_bootstrap is None or not normalized_canonical_url:
        return record
    if record.website_bootstrap.canonical_url == normalized_canonical_url:
        return record
    return record.model_copy(
        update={
            "website_bootstrap": record.website_bootstrap.model_copy(
                update={"canonical_url": normalized_canonical_url}
            ),
            "updated_at": updated_at,
            "source_label": "odoo-stable-target-replacement",
        }
    )


def _normalize_domain(raw_domain: str) -> str:
    return raw_domain.strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")


def _assert_prelaunch_rebuild_policy_allows_request(
    *,
    request: OdooStableTargetReplacementRequest,
    lane: ProductLaneProfile,
    target_name: str,
    domain_hosts: tuple[str, ...],
    first_empty: QualifiedFirstEmptyInputs | None = None,
) -> str:
    if request.data_source_mode == "existing":
        return ""
    if first_empty is not None and first_empty.release_decision_record_id:
        first_empty.validate(request.product, lane.context, lane.instance)
        return first_empty.release_decision_record_id
    policy = lane.odoo_prelaunch_rebuild
    if not policy.enabled:
        raise click.ClickException(
            f"Odoo prelaunch rebuild is not enabled for {request.product} {lane.context}/{lane.instance}."
        )
    if policy.data_source_mode != request.data_source_mode:
        raise click.ClickException(
            "Odoo prelaunch rebuild data source mode mismatch: "
            f"request={request.data_source_mode!r} policy={policy.data_source_mode!r}."
        )
    if first_empty is not None:
        first_empty.validate(request.product, lane.context, lane.instance)
        if (
            first_empty.intent != "replacement"
            or request.data_source_mode != "empty"
            or lane not in first_empty.authority.profile.lanes
        ):
            raise click.ClickException("First-empty qualification does not match this rebuild.")
    if first_empty is None and not lane.odoo_data_policy.allows_rebuild_source(
        request.data_source_mode
    ):
        raise click.ClickException(
            "Odoo lane data policy does not allow prelaunch rebuild data source "
            f"{request.data_source_mode!r} for {request.product} {lane.context}/{lane.instance}."
        )
    if request.confirmation != policy.confirmation:
        raise click.ClickException(
            f"Odoo prelaunch rebuild requires confirmation {policy.confirmation!r}."
        )
    if target_name != policy.expected_target_name:
        raise click.ClickException(
            "Odoo prelaunch rebuild target proof failed: expected target "
            f"{policy.expected_target_name!r}, observed {target_name!r}."
        )
    target_domains = {_normalize_domain(domain) for domain in domain_hosts if domain.strip()}
    missing_domains = tuple(
        domain for domain in policy.expected_domains if domain not in target_domains
    )
    if missing_domains:
        raise click.ClickException(
            "Odoo prelaunch rebuild target proof failed: missing expected domain(s) "
            + ", ".join(missing_domains)
        )
    return policy.approval_issue_url


def _replacement_backup_required(
    profile: LaunchplaneProductProfileRecord,
    lane: ProductLaneProfile,
    request: OdooStableTargetReplacementRequest,
) -> bool:
    return request.data_source_mode != "existing" and profile.odoo_replacement_proof_required(lane)


def _replacement_backup_values(
    record_store: OdooStableTargetReplacementStore,
    lane: ProductLaneProfile,
) -> dict[str, str]:
    record_store.read_dokploy_target_record(
        context_name=lane.context,
        instance_name=lane.instance,
    )
    return _resolve_recorded_runtime_values(
        record_store=record_store,
        context=lane.context,
        instance=lane.instance,
    )


def _replacement_backup_proof(
    *,
    record_store: OdooStableTargetReplacementStore,
    request: OdooStableTargetReplacementRequest,
    backup_record_id: str,
    verification_record_id: str,
) -> dict[str, str]:
    profile = record_store.read_product_profile_record(request.product)
    lane = _read_lane(profile=profile, instance=request.instance)
    if not _replacement_backup_required(profile, lane, request):
        return {}
    proof = read_odoo_backup_restore_proof(
        record_store=record_store,
        context=lane.context,
        instance=lane.instance,
        backup_record_id=backup_record_id,
        verification_record_id=verification_record_id,
        expected_paths=odoo_backup_paths_from_runtime(
            runtime_values=_replacement_backup_values(record_store, lane),
            backup_record_id=backup_record_id,
        ),
    )
    if proof.blockers:
        raise click.ClickException(
            "Replacement backup/restore proof refused: " + "; ".join(proof.blockers)
        )
    return {
        "backup_record_id": backup_record_id,
        "backup_verification_record_id": verification_record_id,
        "backup_verification_nonce": str(proof.evidence["verification_nonce"]),
        "backup_created_at": proof.backup_record.created_at if proof.backup_record else "",
        "backup_verification_created_at": proof.verification_record.created_at
        if proof.verification_record
        else "",
        "database_dump_sha256": str(proof.evidence["database_dump_sha256"]),
        "filestore_archive_sha256": str(proof.evidence["filestore_archive_sha256"]),
    }


def _build_ship_request(
    *,
    plan: OdooStableTargetReplacementPlan,
    target_name: str,
    artifact_id: str,
    source_git_ref: str,
    timeout_seconds: int | None,
    no_cache: bool,
) -> ShipRequest:
    return ShipRequest(
        artifact_id=artifact_id,
        context=plan.context,
        instance=plan.instance,
        source_git_ref=source_git_ref,
        target_name=target_name,
        target_type="compose",
        provider_id="dokploy",
        target_category="compose",
        provider_target_type="compose",
        deploy_mode="dokploy-compose-api",
        wait=True,
        timeout_seconds=timeout_seconds,
        verify_health=False,
        no_cache=no_cache,
        destination_health=HealthcheckEvidence(status="skipped"),
    )


def _build_runtime_identity(
    *,
    plan: OdooStableTargetReplacementPlan,
    deployment_record_id: str,
    artifact_id: str,
    source_git_ref: str,
    image_reference: str,
    deployed_at: str = "",
) -> RuntimeIdentity:
    return RuntimeIdentity(
        product=plan.product,
        context=plan.context,
        instance=plan.instance,
        environment_kind="stable",
        deployment_record_id=deployment_record_id,
        artifact_id=artifact_id,
        source_git_ref=source_git_ref,
        image_reference=image_reference,
        deployed_at=deployed_at,
    )


def _verify_required_runtime_identity_evidence(
    *,
    health_url: str,
    timeout_seconds: int,
    expected_runtime_identity: RuntimeIdentity,
) -> HealthcheckEvidence:
    evidence = HealthcheckEvidence(
        verified=True,
        urls=(health_url,),
        timeout_seconds=timeout_seconds,
        status="fail",
    )
    try:
        healthcheck_pass = wait_for_runtime_identity_healthcheck_with_retry(
            url=health_url,
            timeout_seconds=timeout_seconds,
            expected_runtime_identity=expected_runtime_identity,
            sleep=time.sleep,
            monotonic=time.monotonic,
        )
    except RuntimeIdentityHealthcheckError as error:
        if error.healthcheck_pass is not None:
            return healthcheck_evidence_with_runtime_identity(
                evidence,
                expected_runtime_identity=expected_runtime_identity,
                healthcheck_pass=error.healthcheck_pass,
            )
        return evidence.model_copy(
            update={
                "runtime_identity_status": "unverifiable",
                "runtime_identity_detail": str(error),
            }
        )
    except (click.ClickException, TimeoutError, OSError) as error:
        return evidence.model_copy(
            update={
                "runtime_identity_status": "unverifiable",
                "runtime_identity_detail": str(error),
            }
        )

    verified_evidence = healthcheck_evidence_with_runtime_identity(
        evidence.model_copy(update={"status": "pass"}),
        expected_runtime_identity=expected_runtime_identity,
        healthcheck_pass=healthcheck_pass,
    )
    if verified_evidence.runtime_identity_status != "match":
        return verified_evidence.model_copy(update={"status": "fail"})
    return verified_evidence


def _restore_omits_website_bootstrap(record: OdooInstanceOverrideRecord | None) -> bool:
    return bool(
        record is not None and "deploy" in record.apply_on and record.website_bootstrap is not None
    )


def _public_restore_website_intent_error(
    *,
    data_source_mode: str,
    instance: str,
    public_hosts: tuple[str, ...],
    record: OdooInstanceOverrideRecord | None,
) -> str:
    if (
        data_source_mode == "upstream_restore"
        and instance == "prod"
        and public_hosts
        and not _restore_omits_website_bootstrap(record)
    ):
        return (
            "Public-host upstream restore requires deploy-enabled website bootstrap "
            "intent before provider effects. Read and configure the lane's website "
            "through the supported website-bootstrap service workflow, then replan."
        )
    return ""


def _preflight_fresh_restore_overrides(
    *,
    record_store: object,
    record: OdooInstanceOverrideRecord | None,
    modules: str,
    protected_shopify_store_keys: tuple[str, ...],
) -> None:
    environment = (
        control_plane_odoo_instance_overrides.build_post_deploy_environment(
            record,
            record_store=record_store,
            workflow_intent="deploy",
            protected_shopify_store_keys=protected_shopify_store_keys,
        ).inline_environment
        if record is not None and {"deploy", "restore"}.intersection(record.apply_on)
        else {}
    )
    preflight_fresh_testing_intent(
        modules=modules,
        encoded_payload=environment.get(
            control_plane_odoo_instance_overrides.ODOO_INSTANCE_OVERRIDES_PAYLOAD_ENV_KEY, ""
        ),
    )


def _write_failed_deployment(
    *,
    record_store: OdooStableTargetReplacementStore,
    ship_request: ShipRequest,
    deployment_record_id: str,
    started_at: str,
    resolved_target: ResolvedTargetEvidence | None = None,
    runtime_source: dict[str, str] | None = None,
    runtime_identity: RuntimeIdentity | None = None,
    post_deploy_update: PostDeployUpdateEvidence | None = None,
    destination_health: HealthcheckEvidence | None = None,
    failure: RecordFailure | None = None,
) -> None:
    record = build_deployment_record(
        request=ship_request,
        record_id=deployment_record_id,
        deployment_id="control-plane-dokploy",
        deployment_status="fail",
        started_at=started_at,
        finished_at=utc_now_timestamp(),
        resolved_target=resolved_target,
        runtime_source=runtime_source,
        runtime_identity=runtime_identity,
        post_deploy_update=post_deploy_update,
        destination_health=destination_health,
    )
    record_store.write_deployment_record(record.model_copy(update={"failure": failure}))


def _deploy_step_failure(error: BaseException) -> RecordFailure:
    """The deploy step's failure as its code, fixed description and key names.

    A check before the provider env write raises its own code; anything else in
    the deploy step is ``deploy_failed``. The error's message never reaches it.
    """
    code = ""
    keys: tuple[str, ...] = ()
    if isinstance(error, DurableOperationAuthorizationDeniedError):
        return RecordFailure(
            code=error.code, description="Authorization refused the provider effect."
        )
    if isinstance(error, LaneMovementRefused):
        return error.record_failure()
    if isinstance(error, (OdooFreshTestingIntentRefusedError, ScheduleMaterializationTooLarge)):
        code = error.code
    elif isinstance(error, OdooTargetReplacementStageError):
        code, keys = error.code, error.detail_keys
    elif isinstance(error, PlatformCredentialRefusedError):
        # The site resolver's own refusal, raised before anything is rendered.
        code = deploy_blocked_code("platform_credential_refused")
        keys = tuple(finding.key for finding in error.findings)
    description = deploy_failure_description(code)
    if not description:
        code = DEPLOY_FAILED_CODE
        description = deploy_failure_description(code)
        keys = ()
    return RecordFailure(code=code, description=description, keys=keys)


def _runtime_error_binding_keys(
    error: control_plane_live_target_runtime.LiveTargetRuntimeError,
) -> tuple[str, ...]:
    """The env-key names of a key-safety refusal's findings; nothing else."""
    findings = error.summary.get("findings")
    if not isinstance(findings, list):
        return ()
    return safe_error_detail_keys(
        str(finding.get("binding_key") or "") for finding in findings if isinstance(finding, dict)
    )


def _override_environment_keys(
    environment: dict[str, str], *, context: str, instance: str
) -> tuple[str, ...] | None:
    encoded = environment.get(ODOO_INSTANCE_OVERRIDES_PAYLOAD_ENV_KEY, "").strip()
    if not encoded or len(encoded) > ODOO_OVERRIDE_READ_MAX_BYTES:
        return None
    try:
        payload = OdooPostDeployPayload.model_validate_json(
            base64.b64decode(encoded, validate=True)
        )
    except ValueError:
        return None
    if (payload.context, payload.instance) != (
        context,
        instance,
    ) or payload.schema_version != OdooPostDeployPayload.model_fields["schema_version"].default:
        return None
    keys = payload.required_container_environment_keys
    if len(keys) > ODOO_OVERRIDE_READ_MAX_KEYS or any(not printable_key(key) for key in keys):
        return None
    return keys


def _provider_compose_matches_generated(
    target_payload: JsonObject, rendered_compose: str
) -> bool | None:
    if (
        target_payload.get("sourceType") != "raw"
        or target_payload.get("composePath") != "docker-compose.yml"
    ):
        return None
    from control_plane.production_recipient import read_provider_compose

    try:
        return read_provider_compose(str(target_payload.get("composeFile") or "")) == (
            read_provider_compose(rendered_compose)
        )
    except ValueError:
        return None


def _render_replacement_compose(
    *,
    image_reference: str,
    instance: str,
    domain_hosts: tuple[str, ...],
    runtime_port: int,
    published_copy: TestingPublicationRecord | None,
    generation: FreshOdooTestingGeneration | None,
    workers: int | None = None,
    include_max_locks_per_transaction: bool = False,
) -> str:
    if published_copy is not None:
        return render_maintained_testing_copy(
            published_copy,
            image_reference=image_reference,
            hold_web=web_held_until_integration_readback(instance),
            include_max_locks_per_transaction=include_max_locks_per_transaction,
        )
    return dokploy_compose.render_odoo_raw_compose_file(
        image_reference=image_reference,
        hold_web_until_integration_readback=web_held_until_integration_readback(instance),
        domain_hosts=domain_hosts,
        runtime_port=runtime_port,
        publish_host_ports=generation is None,
        mount_workflow_ssh=generation is None,
        isolated_testing=generation is not None,
        domain_certificate_type=generation.certificate_type if generation is not None else "none",
        workers=workers,
        include_max_locks_per_transaction=include_max_locks_per_transaction,
    )


def _snapshot_current_target(
    *,
    host: str,
    token: str,
    target_record: DokployTargetRecord,
    target_id_record: DokployTargetIdRecord,
    request: DokployRequest,
) -> tuple[OdooStableTargetRuntimeSnapshot, JsonObject]:
    target_payload = dokploy_api.fetch_dokploy_target_payload(
        host=host,
        token=token,
        target_type=target_record.target_type,
        target_id=target_id_record.target_id,
    )
    env_map = dokploy_api.parse_dokploy_env_text(str(target_payload.get("env") or ""))
    live_volume_values = {
        key: env_map.get(key, "").strip() for key in ODOO_REQUIRED_VOLUME_ENV_KEYS
    }
    present_volume_keys = tuple(
        key for key in ODOO_REQUIRED_VOLUME_ENV_KEYS if live_volume_values[key]
    )
    missing_volume_keys = tuple(
        key for key in ODOO_REQUIRED_VOLUME_ENV_KEYS if key not in present_volume_keys
    )
    latest_deployment = dokploy_api.latest_deployment_for_target(
        host=host,
        token=token,
        target_type=target_record.target_type,
        target_id=target_id_record.target_id,
    )
    runtime_identity = _runtime_identity_map(env_map)
    compose_file = str(target_payload.get("composeFile") or "")
    snapshot = OdooStableTargetRuntimeSnapshot(
        target_type=target_record.target_type,
        target_id=target_id_record.target_id,
        target_name=target_record.target_name or str(target_payload.get("name") or "").strip(),
        project_name=target_record.project_name,
        source_type=str(
            target_payload.get("sourceType") or target_record.source_type or ""
        ).strip(),
        compose_path=str(
            target_payload.get("composePath") or target_record.compose_path or ""
        ).strip(),
        compose_file_sha256=dokploy_compose.compose_file_sha256(compose_file)
        if compose_file
        else "",
        override_environment_keys=_override_environment_keys(
            env_map, context=target_record.context, instance=target_record.instance
        ),
        domain_hosts=_domains_for_target(
            host=host,
            token=token,
            target_type=target_record.target_type,
            target_id=target_id_record.target_id,
            request=request,
        ),
        latest_deployment_status=_deployment_value(latest_deployment, "status", "state"),
        latest_deployment_id=_deployment_value(
            latest_deployment, "deploymentId", "deployment_id", "id"
        ),
        env_keys=tuple(sorted(env_map.keys())),
        required_volume_keys_present=present_volume_keys,
        required_volume_keys_missing=missing_volume_keys,
        live_volume_values=live_volume_values,
        runtime_identity_present=bool(runtime_identity),
        runtime_identity_deployment_record_id=runtime_identity.get("deployment_record_id", ""),
    )

    return snapshot, target_payload


def _build_steps(
    *,
    current_target: OdooStableTargetRuntimeSnapshot | None,
    blockers: tuple[str, ...],
    volume_authority_drift_keys: tuple[str, ...],
    plan_strategy: Literal["recreate-in-place", "replace-and-cutover"],
) -> tuple[OdooStableTargetReplacementStep, ...]:
    steps: list[OdooStableTargetReplacementStep] = []
    steps.append(
        OdooStableTargetReplacementStep(
            step_id="inventory",
            status="ready" if current_target is not None else "blocked",
            message="Read current Launchplane target record and live Dokploy payload.",
        )
    )
    steps.append(
        OdooStableTargetReplacementStep(
            step_id="volume-contract",
            status="ready"
            if (
                current_target is not None
                and not current_target.required_volume_keys_missing
                and not volume_authority_drift_keys
            )
            else "blocked",
            message=(
                "Confirm live Odoo data/log/database volumes match DB-backed desired authority."
            ),
        )
    )
    steps.append(
        OdooStableTargetReplacementStep(
            step_id="replacement-apply",
            status="manual" if not blockers else "blocked",
            message=(
                "Future apply should create a replacement target and cut routes over."
                if plan_strategy == "replace-and-cutover"
                else "Future apply should recreate the target only after route and volume proof."
            ),
        )
    )
    steps.append(
        OdooStableTargetReplacementStep(
            step_id="post-deploy-verification",
            status="manual" if not blockers else "blocked",
            message="Run Odoo post-deploy, health, canonical URL, logo, and runtime identity checks.",
        )
    )
    return tuple(steps)


def build_odoo_stable_target_replacement_plan(
    *,
    control_plane_root: Path,
    record_store: OdooStableTargetReplacementStore,
    request: OdooStableTargetReplacementRequest,
    dokploy_request: DokployRequest | None = None,
    dokploy_config_reader: DokployConfigReader | None = None,
    release_decision: ReleaseReviewDecisionRecord | None = None,
) -> OdooStableTargetReplacementPlan:
    resolved_dokploy_request = dokploy_request or dokploy_api.dokploy_request
    resolved_dokploy_config_reader = dokploy_config_reader or dokploy_source.read_dokploy_config
    try:
        profile = record_store.read_product_profile_record(request.product)
    except FileNotFoundError as error:
        raise click.ClickException(
            f"Launchplane has no product profile record for {request.product!r}."
        ) from error
    if profile.driver_id != "odoo":
        raise click.ClickException(
            f"Product {profile.product!r} is configured for driver {profile.driver_id!r}, not odoo."
        )
    lane = _read_lane(profile=profile, instance=request.instance)
    target_record = _read_optional(
        lambda: record_store.read_dokploy_target_record(
            context_name=lane.context, instance_name=lane.instance
        )
    )
    target_id_record = _read_optional(
        lambda: record_store.read_dokploy_target_id_record(
            context_name=lane.context, instance_name=lane.instance
        )
    )
    inventory = _read_optional(
        lambda: record_store.read_environment_inventory(
            context_name=lane.context, instance_name=lane.instance
        )
    )
    published_copy = None
    if (
        isinstance(record_store, PostgresRecordStore)
        and lane.instance == "testing"
        and target_record is not None
        and target_id_record is not None
        and request.strategy == "recreate-in-place"
    ):
        published_copy = published_testing_copy(
            record_store, product=profile.product, context=lane.context
        )
        if published_copy is not None and request.data_source_mode == "existing":
            require_maintained_local_credentials(record_store, published_copy)
    if _requires_two_slot_release(lane, inventory):
        return OdooStableTargetReplacementPlan(
            plan_status="blocked",
            product=profile.product,
            context=lane.context,
            instance=lane.instance,
            strategy=request.strategy,
            target_record_found=target_record is not None,
            target_id_record_found=target_id_record is not None,
            inventory_found=inventory is not None,
            expected_next_target_name="",
            allow_empty_data=request.allow_empty_data,
            data_source_mode=request.data_source_mode,
            blocker_codes=("two_slot_cutover_required",),
            blockers=(
                "Use the lane's two-slot release path. Stable target replacement cannot "
                "replace a configured or recorded two-slot serving project.",
            ),
        )
    blockers: list[str] = []
    blocker_codes: list[str] = []
    blocker_keys: dict[str, tuple[str, ...]] = {}

    def block(
        code: OdooTargetReplacementPlanBlockerCode, message: str, keys: tuple[str, ...] = ()
    ) -> None:
        blocker_codes.append(code)
        blockers.append(message)
        safe_keys = safe_error_detail_keys(keys)
        if safe_keys:
            blocker_keys[code] = safe_keys

    warnings: list[str] = []
    current_target: OdooStableTargetRuntimeSnapshot | None = None
    desired_volume_values: dict[str, str] = {}
    volume_authority_drift_keys: tuple[str, ...] = ()
    retired_provider_keys: set[str] = set()
    delivered_runtime_keys: tuple[str, ...] = ()
    provider_only_keys: set[str] = set()
    if target_record is None:
        block("target_record_missing", "Launchplane has no Dokploy target record for this lane.")
    if target_id_record is None:
        block(
            "target_id_record_missing", "Launchplane has no Dokploy target-id record for this lane."
        )
    if inventory is None:
        warnings.append("Launchplane has no current environment inventory for this lane.")
    if isinstance(target_record, DokployTargetRecord) and target_record.target_type != "compose":
        block("target_not_compose", "Odoo stable replacement currently requires a compose target.")
    approval_issue_url = ""
    destructive_backup_required = _replacement_backup_required(profile, lane, request)
    first_empty: QualifiedFirstEmptyInputs | None = None
    if (
        isinstance(record_store, PostgresRecordStore)
        and lane.instance == "prod"
        and (lane.odoo_data_policy.data_authority == "unknown" or release_decision is not None)
        and request.data_source_mode == "empty"
    ):
        try:
            qualified: QualifiedFirstEmptyInputs = qualify_first_empty_storage(
                record_store,
                root=control_plane_root,
                product=profile.product,
                context=lane.context,
                intent="replacement",
                release_decision=release_decision,
            )
            if qualified.authority.profile != profile:
                raise ValueError("Original product profile changed during planning.")
            first_empty = qualified
            destructive_backup_required = False
        except (ValueError, FileNotFoundError, click.ClickException):
            first_empty = None
            block(
                "prelaunch_rebuild_policy_refused",
                "Current original storage or bootstrap authority is unverified.",
            )
    try:
        generation = read_current_testing_generation(
            record_store,
            product=profile.product,
            context=lane.context,
            instance=lane.instance,
            bootstrap_preparation=True,
        )
    except (ValueError, FileNotFoundError, click.ClickException):
        generation = None
        block(
            "fresh_testing_authority_unverified",
            "The fresh testing generation's resource or credential authority is unverified.",
        )
    refusal = fresh_testing_mode_refusal(generation, request.data_source_mode)
    if refusal is not None:
        block(*refusal)
    fresh_bootstrap = bool(
        generation
        and not generation.completed_at
        and request.data_source_mode == "upstream_restore"
    )
    if fresh_bootstrap:
        # The old target and its data remain in immutable custody. This generation
        # owns only newly qualified storage, so there is no old data to back up.
        # Normal replacements, including every production request, keep their gate.
        if not lane.odoo_data_policy.allows_rebuild_source("upstream_restore"):
            block(
                "prelaunch_rebuild_policy_refused",
                "Fresh testing requires its recorded upstream restore policy.",
            )
        destructive_backup_required = False
        if generation is not None and generation.source_mode == "container-export":
            try:
                if recorded_native_testing_capture(record_store, generation) is None and (
                    native_testing_source_authority(
                        cast(PostgresRecordStore, record_store),
                        profile=profile,
                        testing_context=lane.context,
                    ).binding_sha256
                    != generation.source_binding_sha256
                ):
                    raise ValueError("The reviewed native source changed.")
            except (ValueError, FileNotFoundError):
                block(
                    "fresh_testing_authority_unverified",
                    "The reviewed native source authority is unverified.",
                )
    if destructive_backup_required:
        try:
            odoo_backup_paths_from_runtime(
                runtime_values=_replacement_backup_values(record_store, lane),
                backup_record_id="replacement-plan",
            )
        except (click.ClickException, FileNotFoundError) as error:
            block("backup_restore_proof_required", str(error))
    if request.data_source_mode != "existing" and not request.allow_empty_data:
        block(
            "allow_empty_data_required",
            "Odoo prelaunch rebuild requests must explicitly set allow_empty_data.",
        )
    current_artifact_id = ""
    current_source_git_ref = ""
    if isinstance(inventory, EnvironmentInventory):
        current_artifact_id = (
            inventory.artifact_identity.artifact_id if inventory.artifact_identity else ""
        )
        current_source_git_ref = inventory.source_git_ref
    expected_artifact_id = request.artifact_id or current_artifact_id
    expected_source_git_ref = request.source_git_ref or current_source_git_ref
    artifact_manifest: ArtifactIdentityManifest | None = None
    if expected_artifact_id:
        try:
            artifact_manifest = record_store.read_artifact_manifest(expected_artifact_id)
        except FileNotFoundError:
            artifact_manifest = None
    artifact_matches_profile = (
        artifact_manifest is not None
        and artifact_manifest_matches_image_repository(
            artifact_manifest, expected_repository=profile.image.repository
        )
    )
    recorded_runtime_values: dict[str, str] = {}
    if isinstance(target_record, DokployTargetRecord) and isinstance(
        target_id_record, DokployTargetIdRecord
    ):
        try:
            recorded_runtime_values = _resolve_recorded_runtime_values(
                record_store=record_store,
                context=lane.context,
                instance=lane.instance,
            )
            desired_volume_values = {
                key: recorded_runtime_values.get(key, "").strip()
                for key in ODOO_REQUIRED_VOLUME_ENV_KEYS
            }
        except click.ClickException:
            block(
                "volume_authority_unresolved",
                "Launchplane could not resolve DB-backed Odoo volume authority for this lane.",
            )
        host, token = resolved_dokploy_config_reader(control_plane_root=control_plane_root)
        current_target, live_target_payload = _snapshot_current_target(
            host=host,
            token=token,
            target_record=target_record,
            target_id_record=target_id_record,
            request=resolved_dokploy_request,
        )
        live_runtime_values = dokploy_api.parse_dokploy_env_text(
            str(live_target_payload.get("env") or "")
        )
        try:
            approval_issue_url = (
                ""
                if fresh_bootstrap
                else _assert_prelaunch_rebuild_policy_allows_request(
                    request=request,
                    lane=lane,
                    target_name=current_target.target_name,
                    domain_hosts=current_target.domain_hosts,
                    first_empty=first_empty,
                )
            )
        except click.ClickException as error:
            block("prelaunch_rebuild_policy_refused", str(error))
        if current_target.required_volume_keys_missing and (
            request.data_source_mode == "existing" or not request.allow_empty_data
        ):
            block(
                "volume_env_keys_missing",
                "Current target is missing required Odoo volume env keys: "
                + ", ".join(current_target.required_volume_keys_missing),
                current_target.required_volume_keys_missing,
            )
        if request.data_source_mode == "existing" and desired_volume_values:
            volume_authority_drift_keys = tuple(
                key
                for key in ODOO_REQUIRED_VOLUME_ENV_KEYS
                if desired_volume_values.get(key, "")
                != current_target.live_volume_values.get(key, "")
            )
            if volume_authority_drift_keys:
                block(
                    "volume_authority_drift",
                    "Existing-data target replacement requires live Odoo volume values to match "
                    "DB-backed desired authority for: " + ", ".join(volume_authority_drift_keys),
                    volume_authority_drift_keys,
                )
        if not current_target.domain_hosts and published_copy is None:
            block(
                "domains_missing", "Current target has no discoverable Dokploy domains to cut over."
            )
        if not current_target.runtime_identity_present:
            warnings.append("Current target does not expose a Launchplane runtime identity yet.")
        try:
            declared_runtime_keys = control_plane_live_target_runtime.product_lane_declared_keys(
                record_store=record_store,
                product_name=profile.product,
                context_name=lane.context,
                instance_name=lane.instance,
            )
            # Settings this driver's module and override contracts own.
            driver_owned_keys = {ODOO_ADDONS_PATH_ENV_KEY, ODOO_INSTALL_MODULES_ENV_KEY}
            override_record = _read_odoo_instance_override_record(
                record_store=record_store, context=lane.context, instance=lane.instance
            )
            website_intent_error = _public_restore_website_intent_error(
                data_source_mode=request.data_source_mode,
                instance=lane.instance,
                public_hosts=target_record.public_hosts,
                record=override_record,
            )
            if website_intent_error:
                block("compose_or_override_render_failed", website_intent_error)
            if override_record is not None and "deploy" in override_record.apply_on:
                override = control_plane_odoo_instance_overrides.build_post_deploy_environment(
                    override_record,
                    record_store=record_store,
                    protected_shopify_store_keys=target_record.policies.shopify.protected_store_keys,
                )
                driver_owned_keys.update(override.payload.required_container_environment_keys)
            declared_runtime_keys |= driver_owned_keys
            retired_provider_keys = (
                control_plane_runtime_environments.retired_provider_keys_from_store(
                    record_store=record_store,
                    context_name=lane.context,
                    instance_name=lane.instance,
                )
            )
            site_keys = control_plane_runtime_environments.site_application_keys(
                _site_runtime_key_names(
                    record_store=record_store,
                    context=lane.context,
                    instance=lane.instance,
                )
            )
            if published_copy is not None:
                assert isinstance(record_store, PostgresRecordStore)
                site_keys.difference_update(omitted_maintenance_keys(record_store, lane.context))
            # A lane may retire a key its site's records hold (for example a shared
            # integration setting kept off this lane); the retirement wins and the key
            # is not delivered. Declared and driver keys still cannot be retired.
            control_plane_live_target_runtime.validate_provider_key_retirement(
                record_store=record_store,
                product_name=profile.product,
                context_name=lane.context,
                instance_name=lane.instance,
                retired_keys=retired_provider_keys,
                application_keys=declared_runtime_keys | ODOO_REPLACEMENT_DRIVER_ENV_KEYS,
            )
            # A declaration alone keeps no provider value: what the app gets comes
            # from the site's records.
            application_runtime_keys = driver_owned_keys | (site_keys - retired_provider_keys)
            delivered_runtime_keys = tuple(
                sorted(
                    key
                    for key in application_runtime_keys & (site_keys | live_runtime_values.keys())
                    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                )
            )
            # Rendering checks the image, domains and port before any provider write.
            _render_replacement_compose(
                image_reference=profile.image.repository,
                instance=lane.instance,
                domain_hosts=current_target.domain_hosts,
                runtime_port=profile.runtime_port,
                published_copy=published_copy,
                generation=None,
                include_max_locks_per_transaction="POSTGRES_MAX_LOCKS_PER_TRANSACTION"
                in recorded_runtime_values,
            )
            provider_identity = parse_runtime_identity_payload(
                live_runtime_values.get("LAUNCHPLANE_RUNTIME_IDENTITY_JSON")
            )
            if (
                artifact_manifest is not None
                and artifact_matches_profile
                and expected_artifact_id == current_artifact_id
                and expected_source_git_ref
                == current_source_git_ref
                == artifact_manifest.source_commit
                and provider_identity is not None
                and provider_identity.product == profile.product
                and (provider_identity.context, provider_identity.instance)
                == (lane.context, lane.instance)
                and provider_identity.artifact_id == expected_artifact_id
                and provider_identity.source_git_ref == expected_source_git_ref
                and "fresh_testing_authority_unverified" not in blocker_codes
                and refusal is None
                and (generation is None or generation.completed_at)
            ):
                try:
                    rendered_compose = _render_replacement_compose(
                        image_reference=_artifact_image_reference(artifact_manifest),
                        instance=lane.instance,
                        domain_hosts=current_target.domain_hosts,
                        runtime_port=profile.runtime_port,
                        published_copy=published_copy,
                        generation=generation,
                        workers=dokploy_compose.lane_odoo_workers(recorded_runtime_values),
                        include_max_locks_per_transaction="POSTGRES_MAX_LOCKS_PER_TRANSACTION"
                        in recorded_runtime_values,
                    )
                    current_target.compose_matches_generated = _provider_compose_matches_generated(
                        live_target_payload, rendered_compose
                    )
                except click.ClickException:
                    current_target.compose_matches_generated = None
            if request.data_source_mode == "upstream_restore" and not (
                generation is not None and generation.source_mode == "container-export"
            ):
                for code, message, keys in _upstream_restore_blockers(
                    current_env=live_runtime_values,
                    resolved_runtime_values=recorded_runtime_values,
                    declared_runtime_keys=declared_runtime_keys,
                    retired_provider_keys=retired_provider_keys,
                ):
                    block(code, message, keys)
            # Blocked below, once the artifact says whether this driver sets ODOO_VERSION.
            provider_only_keys = _provider_only_keys(
                current_env=live_runtime_values,
                application_keys=application_runtime_keys,
                retired_keys=retired_provider_keys,
            )
        except control_plane_live_target_runtime.LiveTargetRuntimeError as error:
            block("live_runtime_keys_invalid", str(error))
        except click.ClickException as error:
            reference_error = error.__cause__
            if isinstance(reference_error, ConfigParameterSecretReferenceError):
                # Name the settings whose secret pointers stop the render, never values.
                block(
                    "config_parameter_secret_reference_disagrees"
                    if reference_error.disagrees
                    else "compose_or_override_render_failed",
                    "The lane's secret-backed setting overrides cannot be delivered as stored: "
                    + ", ".join(reference_error.env_keys),
                    reference_error.env_keys,
                )
            else:
                block(
                    "compose_or_override_render_failed",
                    "Launchplane could not render the replacement compose or Odoo instance override payload. "
                    "Review the image, domains and deploy-phase overrides before replacement.",
                )
    elif isinstance(target_record, DokployTargetRecord):
        try:
            approval_issue_url = _assert_prelaunch_rebuild_policy_allows_request(
                request=request,
                lane=lane,
                target_name=target_record.target_name,
                domain_hosts=target_record.domains,
            )
        except click.ClickException as error:
            block("prelaunch_rebuild_policy_refused", str(error))
    if (
        request.expected_current_artifact_id
        and current_artifact_id != request.expected_current_artifact_id
    ):
        block(
            "current_artifact_changed",
            "Current inventory artifact changed after operational readiness preflight.",
        )
    if expected_artifact_id:
        if artifact_manifest is None:
            block(
                "artifact_manifest_missing",
                f"Launchplane has no artifact manifest for {expected_artifact_id!r}.",
            )
        else:
            if not artifact_matches_profile:
                block(
                    "artifact_repository_mismatch",
                    "Selected artifact image repository does not match product profile.",
                )
            if not expected_source_git_ref:
                block(
                    "artifact_source_ref_missing",
                    "Selected artifact is missing immutable source-git evidence.",
                )
            elif artifact_manifest.source_commit != expected_source_git_ref:
                block(
                    "artifact_source_ref_mismatch",
                    "Selected artifact source ref does not match the stored manifest.",
                )
            if ODOO_VERSION_ENV_KEY in provider_only_keys and artifact_odoo_version(
                artifact_manifest
            ):
                # The driver sets ODOO_VERSION from this artifact, so a provider value
                # for it is replaced, not lost. (A retired key is never in this set.)
                provider_only_keys.discard(ODOO_VERSION_ENV_KEY)
                delivered_runtime_keys = tuple(
                    sorted({*delivered_runtime_keys, ODOO_VERSION_ENV_KEY})
                )
            missing_required_modules = missing_required_odoo_modules_from_artifact(
                artifact_manifest
            )
            if missing_required_modules:
                block(
                    "artifact_required_modules_missing",
                    "Odoo target replacement requires artifact odoo_install_modules to declare required module(s): "
                    + ", ".join(missing_required_modules),
                )
            if fresh_bootstrap and isinstance(target_record, DokployTargetRecord):
                try:
                    _preflight_fresh_restore_overrides(
                        record_store=record_store,
                        record=_read_odoo_instance_override_record(
                            record_store=record_store, context=lane.context, instance=lane.instance
                        ),
                        modules=merge_odoo_install_modules(
                            LAUNCHPLANE_REQUIRED_ODOO_MODULES,
                            artifact_manifest.odoo_install_modules,
                            recorded_runtime_values.get(ODOO_INSTALL_MODULES_ENV_KEY, ""),
                        ),
                        protected_shopify_store_keys=target_record.policies.shopify.protected_store_keys,
                    )
                except click.ClickException as error:
                    block(
                        "compose_or_override_render_failed",
                        str(error)
                        if isinstance(error, OdooFreshTestingIntentRefusedError)
                        else "Launchplane could not render the fresh testing restore overrides.",
                    )
    if provider_only_keys:
        block(
            "provider_keys_unrecorded",
            f"Current target has {len(provider_only_keys)} provider-only env key(s) "
            "with no Launchplane record for this site. Record them for the site or "
            "retire them before replacement.",
            tuple(provider_only_keys),
        )
    expected_target_name = (
        target_record.target_name
        if isinstance(target_record, DokployTargetRecord) and target_record.target_name
        else f"{profile.product}-{lane.instance}"
    )
    blockers_tuple = tuple(blockers)
    return OdooStableTargetReplacementPlan(
        plan_status="blocked" if blockers_tuple else "ready",
        product=profile.product,
        context=lane.context,
        instance=lane.instance,
        strategy=request.strategy,
        target_record_found=target_record is not None,
        target_id_record_found=target_id_record is not None,
        inventory_found=inventory is not None,
        current_target=current_target,
        expected_next_target_name=expected_target_name,
        expected_domain_hosts=current_target.domain_hosts if current_target else (),
        base_url=_target_base_url(
            lane=lane,
            domains=current_target.domain_hosts
            if current_target
            else (target_record.domains if isinstance(target_record, DokployTargetRecord) else ()),
            public_hosts=target_record.public_hosts
            if isinstance(target_record, DokployTargetRecord)
            else (),
        ),
        expected_artifact_id=expected_artifact_id,
        expected_source_git_ref=expected_source_git_ref,
        allow_empty_data=request.allow_empty_data,
        data_source_mode=request.data_source_mode,
        approval_issue_url=approval_issue_url,
        destructive_backup_required=destructive_backup_required,
        retired_provider_keys=tuple(sorted(retired_provider_keys)),
        delivered_runtime_keys=delivered_runtime_keys,
        blockers=blockers_tuple,
        blocker_codes=tuple(blocker_codes),
        blocker_keys=blocker_keys,
        warnings=tuple(warnings),
        steps=_build_steps(
            current_target=current_target,
            blockers=blockers_tuple,
            volume_authority_drift_keys=volume_authority_drift_keys,
            plan_strategy=request.strategy,
        ),
    )


def _requires_two_slot_release(lane: ProductLaneProfile, inventory: object) -> bool:
    return lane.odoo_cutover is not None or bool(
        isinstance(inventory, EnvironmentInventory)
        and inventory.runtime_identity is not None
        and inventory.runtime_identity.slot
    )


def _resolve_recorded_runtime_values(
    *,
    record_store: OdooStableTargetReplacementStore,
    context: str,
    instance: str,
) -> dict[str, str]:
    definition = (
        control_plane_runtime_environments.load_optional_runtime_environment_definition_from_store(
            record_store=record_store
        )
    )
    if definition is None:
        raise click.ClickException("Missing DB-backed runtime environment records.")
    values = control_plane_runtime_environments.resolve_values_from_definition(
        definition=definition,
        context_name=context,
        instance_name=instance,
    )
    return values


def _plan_not_ready_code(plan: OdooStableTargetReplacementPlan) -> str:
    """``plan_not_ready`` qualified by the plan's first blocker code, never its message."""
    if not plan.blocker_codes:
        return "plan_not_ready"
    return f"plan_not_ready.{plan.blocker_codes[0]}"[:64]


def _first_release_rendered_receipt(
    *, host: str, token: str, target_id: str, payload: dokploy_api.JsonObject | None = None
) -> dict[str, str]:
    from control_plane.odoo_first_release import first_release_rendered_inputs

    try:
        if payload is None:
            payload = dokploy_api.fetch_dokploy_target_payload(
                host=host, token=token, target_type="compose", target_id=target_id
            )
        return first_release_rendered_inputs(host=host, token=token, payload=payload)
    except (click.ClickException, OSError, ValueError, TypeError, KeyError):
        return {"first_empty_rendered_inputs": "unavailable"}


def execute_odoo_stable_target_replacement_apply(
    *,
    control_plane_root: Path,
    record_store: OdooStableTargetReplacementStore,
    request: OdooStableTargetReplacementApplyRequest,
    dokploy_request: DokployRequest = dokploy_api.dokploy_request,
    provider_effect_checkpoint: Callable[[str], None] | None = None,
    before_records_commit: Callable[[], None] | None = None,
    hold_uncertain_effects: bool = False,
    rollback: bool = False,
    release_website_settings: OdooWebsiteSettingsIntent | None = None,
    restore_release_website_settings: bool = False,
    release_operation: bool = False,
    operation_id: str = "",
    operation_lease_owner: str = "",
    release_decision: ReleaseReviewDecisionRecord | None = None,
) -> OdooStableTargetReplacementApplyResult:
    with _failure_stage("plan_build_failed"):
        plan = build_odoo_stable_target_replacement_plan(
            control_plane_root=control_plane_root,
            record_store=record_store,
            request=OdooStableTargetReplacementRequest(
                product=request.product,
                instance=request.instance,
                strategy=request.strategy,
                allow_empty_data=request.allow_empty_data,
                data_source_mode=request.data_source_mode,
                confirmation=request.confirmation,
                artifact_id=request.artifact_id,
                source_git_ref=request.source_git_ref,
                expected_current_artifact_id=request.expected_current_artifact_id,
            ),
            dokploy_request=dokploy_request,
            release_decision=release_decision,
        )
    if plan.plan_status != "ready" or plan.current_target is None:
        raise OdooTargetReplacementStageError(
            _plan_not_ready_code(plan),
            "Odoo target replacement apply requires a ready replacement plan: "
            + "; ".join(plan.blockers or ("missing current target",)),
            plan.blocker_keys.get(plan.blocker_codes[0], ()) if plan.blocker_codes else (),
        )
    if request.strategy != "recreate-in-place":
        raise OdooTargetReplacementStageError(
            "strategy_unsupported",
            "Odoo target replacement apply supports recreate-in-place only.",
        )

    profile = record_store.read_product_profile_record(request.product)
    lane = _read_lane(profile=profile, instance=request.instance)
    first_empty: QualifiedFirstEmptyInputs | None = None
    from control_plane.contracts.release_review import AbsentProduction

    initial_release = release_decision is not None and isinstance(
        release_decision.checklist.production, AbsentProduction
    )
    if (
        request.instance == "prod"
        and request.data_source_mode == "empty"
        and (lane.odoo_data_policy.data_authority == "unknown" or release_decision is not None)
        and not plan.destructive_backup_required
    ):
        if (
            not isinstance(record_store, PostgresRecordStore)
            or provider_effect_checkpoint is None
            or not operation_id
            or not operation_lease_owner
        ):
            raise click.ClickException(
                "First-empty replacement requires the original service operation."
            )
        try:
            qualified: QualifiedFirstEmptyInputs = qualify_first_empty_storage(
                record_store,
                root=control_plane_root,
                product=profile.product,
                context=lane.context,
                intent="replacement",
                release_decision=release_decision,
            )
            if qualified.authority.profile != profile:
                raise ValueError("Original product profile changed after planning.")
            first_empty = qualified
        except (ValueError, FileNotFoundError) as error:
            raise click.ClickException(
                "Current original storage or bootstrap authority is unverified."
            ) from error
    if _requires_two_slot_release(
        lane,
        _read_optional(
            lambda: record_store.read_environment_inventory(
                context_name=lane.context, instance_name=lane.instance
            )
        ),
    ):
        raise OdooTargetReplacementStageError(
            "plan_not_ready.two_slot_cutover_required",
            "Use the lane's two-slot release path; stable target replacement is refused.",
        )
    target_record = record_store.read_dokploy_target_record(
        context_name=plan.context, instance_name=plan.instance
    )
    target_id_record = record_store.read_dokploy_target_id_record(
        context_name=plan.context, instance_name=plan.instance
    )
    published_copy = (
        published_testing_copy(record_store, product=profile.product, context=plan.context)
        if isinstance(record_store, PostgresRecordStore) and plan.instance == "testing"
        else None
    )
    if published_copy is not None:
        if (
            request.data_source_mode != "existing"
            or provider_effect_checkpoint is None
            or not operation_id
            or not operation_lease_owner
        ):
            raise OdooTargetReplacementStageError(
                "strategy_unsupported",
                "Use the service worker and native rebuild action for this testing copy.",
            )
        original_checkpoint = provider_effect_checkpoint

        def maintained_copy_checkpoint(phase: str) -> None:
            assert isinstance(record_store, PostgresRecordStore)
            if (
                published_testing_copy(record_store, product=profile.product, context=plan.context)
                != published_copy
            ):
                raise ValueError("The adopted testing copy changed before provider dispatch.")
            require_maintained_local_credentials(record_store, published_copy)
            original_checkpoint(phase)

        provider_effect_checkpoint = maintained_copy_checkpoint
    generation = read_current_testing_generation(
        record_store, product=profile.product, context=plan.context, instance=plan.instance
    )
    refusal = fresh_testing_mode_refusal(generation, request.data_source_mode)
    if refusal is not None:
        raise OdooTargetReplacementStageError(*refusal)
    if target_record.target_type != "compose":
        raise OdooTargetReplacementStageError(
            "target_not_compose", "Odoo target replacement apply requires a compose target."
        )
    artifact_id = request.artifact_id or plan.expected_artifact_id
    source_git_ref = request.source_git_ref or plan.expected_source_git_ref
    if not artifact_id.strip():
        raise OdooTargetReplacementStageError(
            "artifact_id_missing",
            "Odoo target replacement apply requires artifact_id or inventory artifact evidence.",
        )
    if not source_git_ref.strip():
        raise OdooTargetReplacementStageError(
            "source_ref_missing",
            "Odoo target replacement apply requires source_git_ref or inventory source git ref evidence.",
        )
    artifact_manifest = record_store.read_artifact_manifest(artifact_id)
    if not artifact_manifest_matches_image_repository(
        artifact_manifest,
        expected_repository=profile.image.repository,
    ):
        raise OdooTargetReplacementStageError(
            "artifact_repository_mismatch",
            "Odoo target replacement artifact image repository does not match product profile.",
        )
    if artifact_manifest.source_commit != source_git_ref:
        raise OdooTargetReplacementStageError(
            "artifact_source_ref_mismatch",
            "Odoo target replacement apply source ref does not match stored artifact manifest. "
            f"Request={source_git_ref} manifest={artifact_manifest.source_commit}.",
        )
    missing_required_modules = missing_required_odoo_modules_from_artifact(artifact_manifest)
    if missing_required_modules:
        raise OdooTargetReplacementStageError(
            "artifact_required_modules_missing",
            "Odoo target replacement apply requires artifact odoo_install_modules to declare required module(s): "
            + ", ".join(missing_required_modules),
        )
    image_reference = _artifact_image_reference(artifact_manifest)
    target_name = (
        plan.current_target.target_name
        or target_record.target_name
        or plan.expected_next_target_name
    )
    deploy_timeout_seconds = (
        request.timeout_seconds
        or target_record.deploy_timeout_seconds
        or dokploy_source.DEFAULT_DOKPLOY_DEPLOY_TIMEOUT_SECONDS
    )
    health_timeout_seconds = (
        request.health_timeout_seconds
        or target_record.healthcheck_timeout_seconds
        or dokploy_source.DEFAULT_DOKPLOY_HEALTH_TIMEOUT_SECONDS
    )
    ship_request = _build_ship_request(
        plan=plan,
        target_name=target_name,
        artifact_id=artifact_id,
        source_git_ref=source_git_ref,
        timeout_seconds=deploy_timeout_seconds,
        no_cache=request.no_cache,
    )
    deployment_record_id = generate_deployment_record_id(
        context_name=plan.context, instance_name=plan.instance
    )
    started_at = utc_now_timestamp()
    resolved_target = ResolvedTargetEvidence(
        target_type="compose",
        target_id=target_id_record.target_id,
        target_name=target_name,
    )
    runtime_identity = _build_runtime_identity(
        plan=plan,
        deployment_record_id=deployment_record_id,
        artifact_id=artifact_id,
        source_git_ref=source_git_ref,
        image_reference=image_reference,
    )
    base_url = _target_base_url(
        lane=lane, domains=plan.expected_domain_hosts, public_hosts=target_record.public_hosts
    )
    health_url = _target_health_url(
        profile=profile,
        lane=lane,
        domains=target_record.domains if target_record.public_hosts else plan.expected_domain_hosts,
        public_hosts=target_record.public_hosts,
    )
    if lane.odoo_data_policy.requires_runtime_identity:
        if not request.verify_health:
            raise OdooTargetReplacementStageError(
                "health_verification_required",
                "Odoo target replacement requires health verification when the lane requires runtime identity.",
            )
        if not health_url:
            raise OdooTargetReplacementStageError(
                "health_url_missing",
                "Odoo target replacement runtime identity verification has no health URL.",
            )

    runtime_source: dict[str, str] = {"data_source_mode": plan.data_source_mode}
    if release_decision is not None:
        runtime_source["first_empty_release_decision"] = release_decision.record_id
        runtime_source["first_empty_release_operation"] = operation_id
    if published_copy is not None:
        runtime_source.update(
            {
                "testing_publication": published_copy.plan.key,
                "testing_candidate": published_copy.plan.candidate.namespace,
            }
        )
    if generation is not None and generation.drill_database:
        runtime_source[TESTING_DRILL_DATABASE_KEY] = generation.drill_database
    base_result = _ApplyResultBase(
        product=plan.product,
        context=plan.context,
        instance=plan.instance,
        deployment_record_id=deployment_record_id,
        target_id=target_id_record.target_id,
        target_name=resolved_target.target_name,
        artifact_id=artifact_id,
        image_reference=image_reference,
    )
    backup_record_id = ""
    verification_record_id = ""
    captured_proof: dict[str, str] = {}

    pending_first_empty_deployment: DeploymentRecord | None = None

    def check_backup_proof(
        *, staged_environment: str | None = None, staged_compose: str | None = None
    ) -> None:
        if initial_release:
            from control_plane.odoo_first_release import require_first_release_placement

            assert isinstance(record_store, PostgresRecordStore)
            assert release_decision is not None
            current_payload = dokploy_api.fetch_dokploy_target_payload(
                host=host, token=token, target_type="compose", target_id=target_id_record.target_id
            )
            require_first_release_placement(
                record_store, release_decision, plan.context, current_payload
            )
            from control_plane.odoo_first_empty_inputs import require_first_release_history

            owned_deployments = require_first_release_history(
                record_store, release_decision, plan.context
            )
            provider_history = dokploy_api.list_deployments_for_target(
                host=host,
                token=token,
                target_type="compose",
                target_id=target_id_record.target_id,
                require_complete=True,
            )
            if any(
                dokploy_api.deployment_key(row) not in owned_deployments
                or not dokploy_api.deployment_is_terminal(row)
                for row in provider_history
            ):
                raise click.ClickException(
                    "An unowned or unfinished deployment protects the original target."
                )
        if first_empty is not None:
            assert isinstance(record_store, PostgresRecordStore)
            try:
                qualify_first_empty_storage(
                    record_store,
                    root=control_plane_root,
                    product=profile.product,
                    context=plan.context,
                    intent="replacement",
                    previous=first_empty,
                    pending_deployment=pending_first_empty_deployment,
                    staged_environment=staged_environment,
                    staged_compose=staged_compose,
                    release_decision=release_decision,
                )
            except (ValueError, FileNotFoundError) as qualification_error:
                raise click.ClickException(
                    "Original empty storage or authority changed before effect."
                ) from qualification_error
            return
        if (
            generation is not None
            and not generation.completed_at
            and request.data_source_mode == "upstream_restore"
        ):
            current = read_current_testing_generation(
                record_store, product=profile.product, context=plan.context, instance=plan.instance
            )
            if not generation_snapshot_matches(current, generation):
                raise click.ClickException("Fresh testing generation changed after planning.")
            return
        with _failure_stage(deploy_blocked_code("backup_restore_proof_required")):
            try:
                current_profile = record_store.read_product_profile_record(request.product)
                current_lane = _read_lane(profile=current_profile, instance=request.instance)
                if (
                    _replacement_backup_required(current_profile, current_lane, request)
                    != plan.destructive_backup_required
                ):
                    raise click.ClickException("Replacement data authority changed after planning.")
                current_proof = _replacement_backup_proof(
                    record_store=record_store,
                    request=request,
                    backup_record_id=backup_record_id,
                    verification_record_id=verification_record_id,
                )
            except FileNotFoundError as error:
                raise click.ClickException(
                    "Replacement backup authority is unavailable."
                ) from error
            if current_proof != captured_proof:
                raise click.ClickException(
                    "Replacement backup/restore proof changed after planning."
                )
            runtime_source.update(current_proof)

    def restore_effect_checkpoint(phase: str) -> None:
        if provider_effect_checkpoint is not None:
            if (
                phase == dokploy_post_deploy.ODOO_POST_DEPLOY_SCHEDULE_TRIGGER
                and plan.data_source_mode == "upstream_restore"
            ):
                provider_effect_checkpoint(TARGET_REPLACEMENT_DESTRUCTIVE_RESTORE)
            provider_effect_checkpoint(phase)
        check_backup_proof()

    odoo_override_record = _read_odoo_instance_override_record(
        record_store=record_store,
        context=plan.context,
        instance=plan.instance,
    )
    website_intent_error = _public_restore_website_intent_error(
        data_source_mode=plan.data_source_mode,
        instance=plan.instance,
        public_hosts=target_record.public_hosts,
        record=odoo_override_record,
    )
    if website_intent_error:
        raise OdooTargetReplacementStageError(
            "plan_not_ready.compose_or_override_render_failed",
            website_intent_error,
        )
    normalized_override_record = (
        fresh_testing_override_record(odoo_override_record, generation)
        if generation is not None and not generation.completed_at
        else _record_with_target_replacement_canonical(
            record=odoo_override_record,
            canonical_url=_target_origin_base_url(
                lane=lane, domains=target_record.domains, public_hosts=target_record.public_hosts
            )
            if target_record.public_hosts
            else base_url,
            updated_at=started_at,
        )
    )
    # Fresh generations bind the recorded intent for recovery. Their canonical
    # URL is a rendered lane value, not a persistent edit of that intent.
    if (
        (generation is None or generation.completed_at)
        and normalized_override_record is not None
        and normalized_override_record is not odoo_override_record
    ):
        record_store.write_odoo_instance_override_record(
            normalized_override_record, expected_record=odoo_override_record
        )
    runtime_override_environment: dict[str, str] = {}
    fresh_authority_snapshot = (
        fresh_testing_authority_sha256(record_store, generation) if generation is not None else ""
    )
    runtime_override_payload = None
    rendering_record = control_plane_odoo_instance_overrides.record_with_public_base_url(
        normalized_override_record
        if normalized_override_record is not None
        and "deploy" in normalized_override_record.apply_on
        else None,
        context=plan.context,
        instance=plan.instance,
        public_hosts=target_record.public_hosts,
        origin_domains=target_record.domains,
        updated_at=started_at,
    )
    if rendering_record is not None:
        runtime_override = control_plane_odoo_instance_overrides.build_post_deploy_environment(
            rendering_record,
            record_store=record_store,
            workflow_intent="deploy",
            protected_shopify_store_keys=target_record.policies.shopify.protected_store_keys,
        )
        runtime_override_environment = runtime_override.inline_environment
        runtime_override_payload = runtime_override.payload
        runtime_source.update(
            {
                "runtime_override_payload_rendered": "true",
                "runtime_override_payload_sha256": runtime_override_payload.wire_sha256,
                "runtime_override_count": str(runtime_override_payload.override_count),
                "runtime_override_website_bootstrap_included": str(
                    runtime_override_payload.website_bootstrap_included
                ).lower(),
                "runtime_override_instance_required": runtime_override_environment.get(
                    control_plane_odoo_instance_overrides.LAUNCHPLANE_INSTANCE_OVERRIDES_REQUIRED_ENV_KEY,
                    "false",
                ),
                "runtime_override_website_bootstrap_required": runtime_override_environment.get(
                    control_plane_odoo_instance_overrides.LAUNCHPLANE_WEBSITE_BOOTSTRAP_REQUIRED_ENV_KEY,
                    "false",
                ),
            }
        )
    else:
        runtime_source["runtime_override_payload_rendered"] = "false"

    production_write_started = False
    native_source = None
    try:
        if (
            generation is not None
            and generation.source_mode == "container-export"
            and not generation.completed_at
        ):
            # Source inspection/probe happens outside DB authority locks and before
            # the first testing provider write. It never exports or changes source.
            try:
                captured_source = recorded_native_testing_capture(record_store, generation)
                native_source = (
                    captured_source.source_observation
                    if captured_source is not None
                    else resolve_native_testing_source(
                        cast(PostgresRecordStore, record_store),
                        root=control_plane_root,
                        profile=profile,
                        testing_context=plan.context,
                        probe=True,
                    )
                )
                if native_source.binding_sha256 != generation.source_binding_sha256:
                    raise ValueError("The reviewed native copy source changed.")
            except ValueError:
                raise OdooTargetReplacementStageError(
                    deploy_blocked_code("upstream_restore_blocked"),
                    "The reviewed native source capability or identity is unverified.",
                ) from None
        with _failure_stage(deploy_blocked_code("provider_target_unreadable")):
            host, token = dokploy_source.read_dokploy_config(control_plane_root=control_plane_root)
            target_payload = dokploy_api.fetch_dokploy_target_payload(
                host=host,
                token=token,
                target_type="compose",
                target_id=target_id_record.target_id,
            )
        with _failure_stage(deploy_blocked_code("site_environment_unresolved")):
            if generation is not None and generation.source_mode == "container-export":
                from control_plane.dokploy.native_copy_stream import (
                    require_registered_remote_server,
                )

                require_registered_remote_server(target_payload.get("serverId"))
            if published_copy is not None:
                assert isinstance(record_store, PostgresRecordStore)
                site_environment = resolve_testing_maintenance_environment(
                    control_plane_root, record_store, published_copy
                )
            else:
                site_environment = (
                    control_plane_runtime_environments.resolve_site_runtime_environment(
                        control_plane_root=control_plane_root,
                        context_name=plan.context,
                        instance_name=plan.instance,
                    )
                )
        # The site's own environment is delivered whole, as live sync does: worker
        # credentials, global values and other sites' values never reach it.
        runtime_environment_values = dict(site_environment.values)
        if generation is not None and not generation.completed_at:
            _preflight_fresh_restore_overrides(
                record_store=record_store,
                record=normalized_override_record,
                modules=merge_odoo_install_modules(
                    LAUNCHPLANE_REQUIRED_ODOO_MODULES,
                    artifact_manifest.odoo_install_modules,
                    runtime_environment_values.get(ODOO_INSTALL_MODULES_ENV_KEY, ""),
                ),
                protected_shopify_store_keys=target_record.policies.shopify.protected_store_keys,
            )
        fresh_restore_source_environment = (
            {
                key: value
                for key, value in runtime_environment_values.items()
                if key.startswith(("ODOO_UPSTREAM_", "DATA_WORKFLOW_SSH_"))
            }
            if generation is not None
            else {}
        )
        try:
            declared_runtime_keys = control_plane_live_target_runtime.product_lane_declared_keys(
                record_store=record_store,
                product_name=plan.product,
                context_name=plan.context,
                instance_name=plan.instance,
            )
            # Settings this driver's module and override contracts own.
            driver_owned_keys = {ODOO_ADDONS_PATH_ENV_KEY, ODOO_INSTALL_MODULES_ENV_KEY}
            if runtime_override_payload is not None:
                driver_owned_keys.update(
                    runtime_override_payload.required_container_environment_keys
                )
            declared_runtime_keys |= driver_owned_keys
            # A declaration alone keeps no provider value: what the app gets comes
            # from the site's records.
            application_runtime_keys = driver_owned_keys | runtime_environment_values.keys()
            retired_provider_keys = (
                control_plane_runtime_environments.retired_provider_keys_from_store(
                    record_store=record_store,
                    context_name=plan.context,
                    instance_name=plan.instance,
                )
            )
            if retired_provider_keys != set(plan.retired_provider_keys):
                raise OdooTargetReplacementStageError(
                    deploy_blocked_code("retirement_changed"),
                    "Provider key retirement changed during execution; review current configuration.",
                    tuple(retired_provider_keys ^ set(plan.retired_provider_keys)),
                )
            control_plane_live_target_runtime.validate_provider_key_retirement(
                record_store=record_store,
                product_name=plan.product,
                context_name=plan.context,
                instance_name=plan.instance,
                retired_keys=retired_provider_keys,
                application_keys=declared_runtime_keys | ODOO_REPLACEMENT_DRIVER_ENV_KEYS,
            )
            runtime_secret_binding_keys = (
                control_plane_live_target_runtime.require_product_profile_runtime_secret_keys(
                    record_store=record_store,
                    product_name=plan.product,
                    context_name=plan.context,
                    instance_name=plan.instance,
                )
            )
            if published_copy is not None:
                assert isinstance(record_store, PostgresRecordStore)
                runtime_secret_binding_keys.difference_update(
                    omitted_maintenance_keys(record_store, plan.context)
                )
            # Check every secret this deployment carries, including ones the profile
            # doesn't declare, such as an override's secret-backed addon setting.
            transported_secret_keys = (
                control_plane_live_target_runtime.transported_runtime_secret_keys(
                    record_store=record_store,
                    context_name=plan.context,
                    instance_name=plan.instance,
                    transported_keys=runtime_environment_values,
                )
            )
            runtime_key_safety = (
                control_plane_live_target_runtime.evaluate_runtime_key_safety_for_live_target_sync(
                    record_store=record_store,
                    context_name=plan.context,
                    instance_name=plan.instance,
                    required_binding_keys=tuple(
                        sorted(runtime_secret_binding_keys | transported_secret_keys)
                    ),
                )
            )
        except control_plane_live_target_runtime.LiveTargetRuntimeError as error:
            raise OdooTargetReplacementStageError(
                deploy_blocked_code_for_runtime_error(error.code),
                control_plane_live_target_runtime.runtime_key_safety_error_message(error),
                _runtime_error_binding_keys(error),
            ) from error
        runtime_source.update(
            {
                f"runtime_key_safety_{key}": str(value)
                for key, value in runtime_key_safety.items()
                if key in {"required", "status", "policy_record_id", "policy_sha256"}
            }
        )
        compose_file = _render_replacement_compose(
            image_reference=image_reference,
            instance=plan.instance,
            domain_hosts=plan.expected_domain_hosts,
            runtime_port=profile.runtime_port,
            published_copy=published_copy,
            generation=generation,
            workers=dokploy_compose.lane_odoo_workers(runtime_environment_values),
            include_max_locks_per_transaction="POSTGRES_MAX_LOCKS_PER_TRANSACTION"
            in runtime_environment_values,
        )
        current_env_map = dokploy_api.parse_dokploy_env_text(str(target_payload.get("env") or ""))
        current_identity = _runtime_identity_map(current_env_map)
        try:
            inventory = record_store.read_environment_inventory(
                context_name=plan.context, instance_name=plan.instance
            )
        except FileNotFoundError:
            inventory = None
        # Provider identity is written before post-deploy succeeds. A failed
        # forward attempt must not grant its own retry a historical exception.
        allow_historical_sender_contract = rollback or (
            inventory is not None
            and inventory.deploy.status == "pass"
            and inventory.post_deploy_update.status != "fail"
            and inventory.artifact_identity is not None
            and inventory.artifact_identity.artifact_id == artifact_id
            and inventory.source_git_ref == source_git_ref
            and all(
                current_identity.get(key) == value
                for key, value in {
                    "product": profile.product,
                    "context": plan.context,
                    "instance": plan.instance,
                    "artifact_id": artifact_id,
                    "source_git_ref": source_git_ref,
                    "image_reference": image_reference,
                }.items()
            )
        )
        if (
            ODOO_VERSION_ENV_KEY in current_env_map
            and ODOO_VERSION_ENV_KEY not in retired_provider_keys
            and artifact_odoo_version(artifact_manifest)
        ):
            # A lane that carries ODOO_VERSION keeps it, set from the artifact below,
            # whatever value the provider holds.
            application_runtime_keys.add(ODOO_VERSION_ENV_KEY)
        application_env = {
            key: value
            for key, value in (current_env_map | runtime_environment_values).items()
            if key in application_runtime_keys
        }
        # Validate the inputs of this driver's rendered template before any
        # provider write. A profile omission must not erase a required setting
        # or silently reset a configured compose option to its default.
        required_compose_keys = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*):\?", compose_file))
        missing_compose_keys = sorted(
            key for key in required_compose_keys if not application_env.get(key, "").strip()
        )
        if missing_compose_keys:
            raise OdooTargetReplacementStageError(
                deploy_blocked_code("compose_keys_missing"),
                "Odoo target replacement requires application env key(s): "
                + ", ".join(missing_compose_keys),
                tuple(missing_compose_keys),
            )
        if (
            plan.data_source_mode == "existing"
            and control_plane_live_target_runtime.retained_database_password_changed(
                instance_name=plan.instance,
                desired_env=application_env,
                live_env=current_env_map,
            )
        ):
            code = deploy_blocked_code("retained_database_credential_changed")
            raise OdooTargetReplacementStageError(
                code, deploy_failure_description(code), ("ODOO_DB_PASSWORD",)
            )
        if request.data_source_mode == "upstream_restore" and not (
            generation is not None and generation.source_mode == "container-export"
        ):
            configuration_blockers = _upstream_restore_blockers(
                current_env=current_env_map,
                resolved_runtime_values=runtime_environment_values,
                declared_runtime_keys=declared_runtime_keys,
                retired_provider_keys=retired_provider_keys,
            )
            if configuration_blockers:
                raise OdooTargetReplacementStageError(
                    deploy_blocked_code("upstream_restore_blocked"),
                    "; ".join(message for _code, message, _keys in configuration_blockers),
                    tuple(key for _code, _message, keys in configuration_blockers for key in keys),
                )
        if generation is not None:
            for key in fresh_restore_source_environment:
                runtime_environment_values.pop(key, None)
                application_runtime_keys.discard(key)
        provider_only_keys = _provider_only_keys(
            current_env=current_env_map,
            application_keys=application_runtime_keys | fresh_restore_source_environment.keys(),
            retired_keys=retired_provider_keys,
        )
        if provider_only_keys:
            raise OdooTargetReplacementStageError(
                deploy_blocked_code("provider_only_keys"),
                "Odoo target replacement found "
                f"{len(provider_only_keys)} provider-only env key(s) with no Launchplane "
                "record for this site. Record them for the site or retire them before "
                "replacement.",
                tuple(provider_only_keys),
            )
        # Qualify both provider parsing and Compose's generated .env stage
        # before allocation, schedule or provider effects.
        unportable_keys: list[str] = []
        for key, value in runtime_environment_values.items():
            try:
                dokploy_api.serialize_dokploy_env_text({key: value}, target_type="compose")
            except dokploy_api.DokployEnvironmentEncodingError:
                unportable_keys.append(key)
        if unportable_keys:
            raise OdooTargetReplacementStageError(
                deploy_blocked_code("unportable_values"),
                "Odoo target replacement cannot carry the value of env key(s) "
                + ", ".join(unportable_keys)
                + " in the provider env; use values supported by the provider format.",
                tuple(sorted(unportable_keys)),
            )
        if runtime_override_payload is not None:
            missing_override_secret_keys = tuple(
                key
                for key in runtime_override_payload.required_container_environment_keys
                if not application_env.get(key, "").strip()
            )
            if missing_override_secret_keys:
                raise OdooTargetReplacementStageError(
                    deploy_blocked_code("override_secret_keys_missing"),
                    "Odoo target replacement requires override secret env key(s) before deployment: "
                    + ", ".join(missing_override_secret_keys),
                    missing_override_secret_keys,
                )
        # Malformed multiline fragments can contain secrets in their parsed key
        # names, so record only a count of discarded provider entries.
        runtime_source["discarded_provider_env_key_count"] = str(
            len(
                current_env_map.keys() - application_runtime_keys - ODOO_REPLACEMENT_DRIVER_ENV_KEYS
            )
        )
        if retired_provider_keys:
            runtime_source["retired_provider_keys"] = ",".join(sorted(retired_provider_keys))
            runtime_source["retired_provider_key_count"] = str(
                len(retired_provider_keys & current_env_map.keys())
            )
        runtime_source.update(
            {
                f"rendered_{key}": value
                for key, value in _raw_compose_route_evidence(
                    compose_file=compose_file,
                    domain_hosts=plan.expected_domain_hosts,
                ).items()
            }
        )
        if not rollback:
            desired_build = LaneBuild(artifact_id, source_git_ref, image_reference)
            if release_decision is None or plan.instance != "prod":
                require_forward_lane_build(
                    record_store=record_store,
                    profile=profile,
                    context=plan.context,
                    instance=plan.instance,
                    desired=desired_build,
                )
            else:
                from control_plane.odoo_first_release import first_release_lane_build

                require_forward_build(
                    record_store=record_store,
                    profile=profile,
                    current=first_release_lane_build(
                        record_store, release_decision, plan.context, desired_build
                    ),
                    desired=desired_build,
                )
            current_identity = _runtime_identity_map(current_env_map)
            if current_identity:
                if (
                    current_identity.get("product", "") not in {"", profile.product}
                    or current_identity.get("context") != plan.context
                    or current_identity.get("instance") != plan.instance
                ):
                    raise LaneMovementRefused("source_order_unverified")
                require_forward_build(
                    record_store=record_store,
                    profile=profile,
                    current=LaneBuild(
                        current_identity.get("artifact_id", ""),
                        current_identity.get("source_git_ref", ""),
                        current_identity.get("image_reference", ""),
                    ),
                    desired=desired_build,
                )
        legacy_odoo_install_modules = current_env_map.get(ODOO_INSTALL_MODULES_ENV_KEY, "")
        # Rebuild only application-authorized values. Retaining arbitrary provider
        # keys would preserve worker credentials (including malformed multiline
        # fragments) from an earlier failed environment write.
        desired_env_map = {
            key: value for key, value in current_env_map.items() if key in application_runtime_keys
        }
        for key in dokploy_post_deploy.ODOO_RUNTIME_OVERRIDE_TARGET_ENV_KEYS:
            desired_env_map.pop(key, None)
        desired_env_map.pop(ODOO_INSTALL_MODULES_ENV_KEY, None)
        desired_env_map.update(runtime_environment_values)
        desired_env_map.update(runtime_override_environment)
        runtime_source["artifact_odoo_version"] = apply_artifact_odoo_version(
            desired_env_map,
            artifact_manifest=artifact_manifest,
            declared_keys=application_runtime_keys | declared_runtime_keys,
        )
        addons_path = merge_required_odoo_addons_path(
            desired_env_map.get(ODOO_ADDONS_PATH_ENV_KEY, "")
        )
        if addons_path:
            desired_env_map[ODOO_ADDONS_PATH_ENV_KEY] = addons_path
        else:
            desired_env_map.pop(ODOO_ADDONS_PATH_ENV_KEY, None)
        explicit_odoo_install_modules = desired_env_map.get(ODOO_INSTALL_MODULES_ENV_KEY, "")
        manifest_odoo_install_modules = artifact_manifest.odoo_install_modules
        fallback_odoo_install_modules = (
            "" if manifest_odoo_install_modules else legacy_odoo_install_modules
        )
        desired_env_map[ODOO_INSTALL_MODULES_ENV_KEY] = merge_odoo_install_modules(
            LAUNCHPLANE_REQUIRED_ODOO_MODULES,
            manifest_odoo_install_modules,
            fallback_odoo_install_modules,
            explicit_odoo_install_modules,
        )
        runtime_source["required_odoo_modules"] = ",".join(LAUNCHPLANE_REQUIRED_ODOO_MODULES)
        runtime_source["required_odoo_addon_paths"] = ",".join(
            LAUNCHPLANE_REQUIRED_ODOO_ADDON_PATHS
        )
        runtime_source["odoo_addons_path"] = desired_env_map.get(ODOO_ADDONS_PATH_ENV_KEY, "")
        runtime_source["artifact_odoo_install_modules"] = ",".join(
            artifact_manifest.odoo_install_modules
        )
        runtime_source["odoo_install_modules"] = desired_env_map[ODOO_INSTALL_MODULES_ENV_KEY]
        for key, legacy_value in ODOO_DISCARDED_LEGACY_PROVIDER_ENV.items():
            if desired_env_map.get(key, "").strip() == legacy_value:
                desired_env_map.pop(key, None)
        desired_env_map["PLATFORM_CONTEXT"] = plan.context
        desired_env_map["PLATFORM_INSTANCE"] = plan.instance
        desired_env_map.update(dict.fromkeys(COMPOSE_IMAGE_REFERENCE_ENV_KEYS, image_reference))
        desired_env_map.update(runtime_identity_env(runtime_identity))
        prepared_env_text = dokploy_api.serialize_dokploy_env_text(
            desired_env_map,
            target_type="compose",
            compose_type=str(target_payload.get("composeType") or "docker-compose"),
            current_env_text=str(target_payload.get("env") or ""),
        )
        if release_decision is not None:
            runtime_source["first_empty_provider_env_sha256"] = hashlib.sha256(
                prepared_env_text.encode()
            ).hexdigest()
            runtime_source["first_empty_provider_compose_sha256"] = hashlib.sha256(
                compose_file.encode()
            ).hexdigest()
        if initial_release:
            runtime_source["first_empty_provider_deployment_title"] = (
                f"launchplane:{deployment_record_id}"
            )
        pending_deployment = build_deployment_record(
            request=ship_request,
            record_id=deployment_record_id,
            deployment_id="control-plane-dokploy",
            deployment_status="pending",
            started_at=started_at,
            finished_at="",
            resolved_target=resolved_target,
            runtime_source=runtime_source,
            runtime_identity=runtime_identity,
            destination_health=HealthcheckEvidence(status="pending")
            if request.verify_health
            else HealthcheckEvidence(),
        )
        record_store.write_deployment_record(pending_deployment)
        if first_empty is not None:
            pending_first_empty_deployment = pending_deployment
        if plan.destructive_backup_required:
            with _failure_stage(deploy_blocked_code("backup_restore_proof_required")):
                backup_record_id = "replacement-" + uuid4().hex
                runtime_source["backup_record_id"] = backup_record_id
                values = _replacement_backup_values(record_store, lane)
                capture = execute_odoo_prod_backup_gate(
                    control_plane_root=control_plane_root,
                    record_store=record_store,
                    request=OdooProdBackupGateRequest(
                        context=plan.context,
                        instance=plan.instance,
                        backup_record_id=backup_record_id,
                        timeout_seconds=request.timeout_seconds,
                    ),
                    runtime_values=values,
                    provider_effect_checkpoint=provider_effect_checkpoint,
                )
                if capture.backup_status != "pass":
                    raise click.ClickException(
                        "Replacement backup capture failed before target mutation."
                    )
                backup_verification = execute_odoo_prod_backup_verification(
                    control_plane_root=control_plane_root,
                    record_store=record_store,
                    request=OdooProdBackupVerificationRequest(
                        context=plan.context,
                        instance=plan.instance,
                        backup_record_id=backup_record_id,
                        timeout_seconds=request.timeout_seconds,
                    ),
                    runtime_values=values,
                    provider_effect_checkpoint=provider_effect_checkpoint,
                )
                verification_record_id = backup_verification.verification_record_id
                runtime_source["backup_verification_record_id"] = verification_record_id
                if backup_verification.verification_status != "pass":
                    raise click.ClickException(
                        "Replacement backup verification failed before target mutation."
                    )
                captured_proof = _replacement_backup_proof(
                    record_store=record_store,
                    request=request,
                    backup_record_id=backup_record_id,
                    verification_record_id=verification_record_id,
                )
        if provider_effect_checkpoint is not None:
            provider_effect_checkpoint(TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE)
        if (
            generation is not None
            and fresh_testing_authority_sha256(record_store, generation) != fresh_authority_snapshot
        ):
            raise click.ClickException(
                "Fresh testing authority changed while preparing its runtime values."
            )
        check_backup_proof()
        production_write_started = True
        raw_compose_evidence = dokploy_compose.sync_dokploy_compose_raw_source(
            host=host,
            token=token,
            compose_id=target_id_record.target_id,
            compose_name=resolved_target.target_name,
            target_payload=target_payload,
            compose_file=compose_file,
        )
        runtime_source.update(
            {f"raw_compose_{key}": value for key, value in raw_compose_evidence.items()}
        )
        for domain_host in plan.expected_domain_hosts:
            dokploy_compose.ensure_compose_web_domain_route(
                host=host,
                token=token,
                compose_id=target_id_record.target_id,
                domain_host=domain_host,
                runtime_port=profile.runtime_port,
                **(
                    {"certificate_type": generation.certificate_type}
                    if generation is not None
                    else {}
                ),
            )
        raw_domains = dokploy_request(
            host=host,
            token=token,
            path="/api/domain.byComposeId",
            query={"composeId": target_id_record.target_id},
        )
        runtime_source.update(
            {
                f"domain_route_{key}": value
                for key, value in _dokploy_domain_route_evidence(
                    raw_domains=raw_domains,
                    expected_domain_hosts=plan.expected_domain_hosts,
                    runtime_port=profile.runtime_port,
                ).items()
            }
        )
        converted_compose_file = dokploy_compose.fetch_dokploy_converted_compose_file(
            host=host,
            token=token,
            compose_id=target_id_record.target_id,
        )
        runtime_source.update(
            {
                f"converted_{key}": value
                for key, value in _raw_compose_route_evidence(
                    compose_file=converted_compose_file,
                    domain_hosts=plan.expected_domain_hosts,
                ).items()
            }
        )
        dokploy_api.update_dokploy_target_env(
            host=host,
            token=token,
            target_type="compose",
            target_id=target_id_record.target_id,
            target_payload=target_payload,
            env_text=prepared_env_text,
        )
        refreshed_payload = dokploy_api.fetch_dokploy_target_payload(
            host=host,
            token=token,
            target_type="compose",
            target_id=target_id_record.target_id,
        )
        live_compose_file = str(refreshed_payload.get("composeFile") or "")
        runtime_source.update(
            {
                f"live_{key}": value
                for key, value in _raw_compose_route_evidence(
                    compose_file=live_compose_file,
                    domain_hosts=plan.expected_domain_hosts,
                ).items()
            }
        )
        runtime_source["live_source_type"] = str(refreshed_payload.get("sourceType") or "")
        runtime_source["live_compose_path"] = str(refreshed_payload.get("composePath") or "")
        runtime_source.update(
            {
                f"pre_deploy_{key}": value
                for key, value in _dokploy_compose_metadata_evidence(refreshed_payload).items()
            }
        )
        refreshed_env_map = dokploy_api.parse_dokploy_env_text(
            str(refreshed_payload.get("env") or "")
        )
        if retired_provider_keys & refreshed_env_map.keys():
            raise click.ClickException(
                "Odoo target replacement did not remove every retired provider key."
            )
        missing_keys = sorted(
            key for key, value in desired_env_map.items() if refreshed_env_map.get(key, "") != value
        )
        missing_keys = sorted(
            set(missing_keys)
            | set(
                dokploy_api.compose_unqualified_keys(
                    str(refreshed_payload.get("env") or ""),
                    dokploy_api.compose_literal_keys(prepared_env_text),
                )
            )
        )
        if missing_keys:
            raise click.ClickException(
                "Odoo target replacement env did not persist key(s): " + ", ".join(missing_keys)
            )
        latest_before = dokploy_api.latest_deployment_for_target(
            host=host,
            token=token,
            target_type="compose",
            target_id=target_id_record.target_id,
        )
        if first_empty is not None or initial_release:
            if provider_effect_checkpoint is not None:
                provider_effect_checkpoint(TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE)
            check_backup_proof(staged_environment=prepared_env_text, staged_compose=compose_file)
        runtime_source["provider_deploy_started_at"] = utc_now_timestamp()
        dokploy_api.trigger_deployment(
            host=host,
            token=token,
            target_type="compose",
            target_id=target_id_record.target_id,
            no_cache=request.no_cache,
            **(
                {"title": runtime_source["first_empty_provider_deployment_title"]}
                if initial_release
                else {}
            ),
        )
        dokploy_api.wait_for_target_deployment(
            host=host,
            token=token,
            target_type="compose",
            target_id=target_id_record.target_id,
            before_key=dokploy_api.deployment_key(latest_before),
            timeout_seconds=deploy_timeout_seconds,
            **(
                {"deployment_title": runtime_source["first_empty_provider_deployment_title"]}
                if initial_release
                else {}
            ),
        )
        if initial_release:
            history = dokploy_api.list_deployments_for_target(
                host=host,
                token=token,
                target_type="compose",
                target_id=target_id_record.target_id,
                require_complete=True,
            )
            matches = [
                row
                for row in history
                if row.get("title") == runtime_source["first_empty_provider_deployment_title"]
            ]
            if (
                len(matches) != 1
                or not dokploy_api.deployment_key(matches[0])
                or not dokploy_api.deployment_is_terminal(matches[0])
            ):
                raise click.ClickException(
                    "The initial release's original provider deployment is unverified."
                )
            runtime_source["first_empty_provider_deployment_id"] = dokploy_api.deployment_key(
                matches[0]
            )
        runtime_source["provider_deploy_finished_at"] = utc_now_timestamp()
        deployed_payload = dokploy_api.fetch_dokploy_target_payload(
            host=host,
            token=token,
            target_type="compose",
            target_id=target_id_record.target_id,
        )
        if initial_release:
            runtime_source.update(
                _first_release_rendered_receipt(
                    host=host,
                    token=token,
                    target_id=target_id_record.target_id,
                    payload=deployed_payload,
                )
            )
        runtime_source.update(
            {
                f"post_deploy_{key}": value
                for key, value in _dokploy_compose_metadata_evidence(deployed_payload).items()
            }
        )
        deployed_converted_compose_file = dokploy_compose.fetch_dokploy_converted_compose_file(
            host=host,
            token=token,
            compose_id=target_id_record.target_id,
        )
        runtime_source.update(
            {
                f"post_deploy_converted_{key}": value
                for key, value in _raw_compose_route_evidence(
                    compose_file=deployed_converted_compose_file,
                    domain_hosts=plan.expected_domain_hosts,
                ).items()
            }
        )
        deployed_app_name = str(deployed_payload.get("appName") or "")
        deployed_server_id = str(deployed_payload.get("serverId") or "").strip()
        container_query: dict[str, str] = {
            "appName": deployed_app_name,
            "appType": "docker-compose",
        }
        if deployed_server_id:
            container_query["serverId"] = deployed_server_id
        containers_payload = dokploy_request(
            host=host,
            token=token,
            path="/api/docker.getContainersByAppNameMatch",
            query=container_query,
        )
        web_container = _web_container_for_app(
            containers_payload=containers_payload,
            app_name=deployed_app_name,
        )
        config_payload: JsonValue | None = None
        if web_container is not None and _container_id(web_container):
            config_query = {"containerId": _container_id(web_container)}
            if deployed_server_id:
                config_query["serverId"] = deployed_server_id
            config_payload = dokploy_request(
                host=host,
                token=token,
                path="/api/docker.getConfig",
                query=config_query,
            )
        runtime_source.update(
            {
                f"post_deploy_{key}": value
                for key, value in _dokploy_container_route_evidence(
                    containers_payload=containers_payload,
                    config_payload=config_payload,
                    app_name=deployed_app_name,
                    server_id=deployed_server_id,
                    expected_domain_hosts=plan.expected_domain_hosts,
                ).items()
            }
        )
    except (click.ClickException, OSError) as error:
        if initial_release and isinstance(error, dokploy_api.DokployDeploymentFailed):
            runtime_source["first_empty_provider_deployment_id"] = error.deployment_id
            runtime_source.update(
                _first_release_rendered_receipt(
                    host=host,
                    token=token,
                    target_id=target_id_record.target_id,
                )
            )
        if (
            plan.instance == "prod"
            and not production_write_started
            and isinstance(error, LaneMovementRefused)
            and error.code == "source_order_unavailable"
        ):
            raise
        uncertain = (
            hold_uncertain_effects
            and production_write_started
            and not isinstance(error, dokploy_api.DokployDeploymentFailed)
        )
        if isinstance(error, OSError) and not uncertain:
            raise
        if uncertain:
            runtime_source["provider_outcome"] = "uncertain"
        failure = _deploy_step_failure(error)
        _write_failed_deployment(
            record_store=record_store,
            ship_request=ship_request,
            deployment_record_id=deployment_record_id,
            started_at=started_at,
            resolved_target=resolved_target,
            runtime_source=runtime_source,
            runtime_identity=runtime_identity,
            destination_health=HealthcheckEvidence(status="skipped"),
            failure=failure,
        )
        if uncertain:
            raise OdooProviderEffectUncertainError(
                "Odoo provider effect requires reconciliation."
            ) from error
        if isinstance(error, LaneMovementRefused) and error.code == "source_order_unavailable":
            raise
        return base_result.result(
            deploy_status="fail",
            runtime_identity_injected=False,
            runtime_source=runtime_source,
            error_message=str(error),
            error_code=failure.code,
            error_detail_keys=failure.keys,
        )

    runtime_source["post_deploy_started_at"] = utc_now_timestamp()
    post_deploy_phase: OdooOverrideApplyPhase = (
        "restore" if plan.data_source_mode == "upstream_restore" else "deploy"
    )
    try:
        if post_deploy_phase == "restore":
            check_backup_proof()
        with _failure_stage("post_deploy_setup_failed"):
            post_deploy_result = execute_odoo_post_deploy(
                control_plane_root=control_plane_root,
                record_store=record_store,
                request=OdooPostDeployRequest(
                    context=plan.context,
                    instance=plan.instance,
                    phase=post_deploy_phase,
                ),
                artifact_id=artifact_id,
                release_website_settings=release_website_settings,
                restore_release_website_settings=restore_release_website_settings,
                release_operation=release_operation,
                release_decision=release_decision if initial_release else None,
                rollback=rollback,
                run_destructive_restore=plan.data_source_mode == "upstream_restore",
                provider_effect_checkpoint=(
                    restore_effect_checkpoint
                    if post_deploy_phase == "restore"
                    else provider_effect_checkpoint
                ),
                hold_uncertain_effects=hold_uncertain_effects,
                allow_historical_sender_contract=allow_historical_sender_contract,
                schedule_execution_timeout_seconds=(
                    request.timeout_seconds if plan.data_source_mode == "upstream_restore" else None
                ),
                fresh_testing_generation=generation
                if generation is not None
                and post_deploy_phase == "restore"
                and not generation.completed_at
                else None,
                fresh_restore_source_environment=fresh_restore_source_environment,
                fresh_native_source=native_source,
            )
    except OdooProviderEffectUncertainError:
        runtime_source["provider_outcome"] = "uncertain"
        _write_failed_deployment(
            record_store=record_store,
            ship_request=ship_request,
            deployment_record_id=deployment_record_id,
            started_at=started_at,
            resolved_target=resolved_target,
            runtime_source=runtime_source,
            runtime_identity=runtime_identity,
            post_deploy_update=PostDeployUpdateEvidence(
                attempted=True, status="fail", detail="Post-deploy outcome requires reconciliation."
            ),
            destination_health=HealthcheckEvidence(status="skipped"),
        )
        raise
    except (
        OdooTargetReplacementStageError,
        OdooFreshTestingIntentRefusedError,
        ScheduleMaterializationTooLarge,
        DurableOperationAuthorizationDeniedError,
    ) as error:
        _write_failed_deployment(
            record_store=record_store,
            ship_request=ship_request,
            deployment_record_id=deployment_record_id,
            started_at=started_at,
            resolved_target=resolved_target,
            runtime_source=runtime_source,
            runtime_identity=runtime_identity,
            post_deploy_update=PostDeployUpdateEvidence(
                attempted=True,
                status="fail",
                detail=deploy_failure_description(getattr(error, "code", ""))
                or "Post-deploy setup failed.",
            ),
            destination_health=HealthcheckEvidence(status="skipped"),
            failure=_deploy_step_failure(error),
        )
        raise
    post_deploy_evidence = PostDeployUpdateEvidence(
        attempted=True,
        status=post_deploy_result.post_deploy_status,
        detail=post_deploy_result.error_message
        or "Odoo post-deploy completed after stable target replacement apply.",
        evidence=post_deploy_result.override_evidence,
    )
    if post_deploy_result.post_deploy_status != "pass":
        _write_failed_deployment(
            record_store=record_store,
            ship_request=ship_request,
            deployment_record_id=deployment_record_id,
            started_at=started_at,
            resolved_target=resolved_target,
            runtime_source=runtime_source,
            runtime_identity=runtime_identity,
            post_deploy_update=post_deploy_evidence,
            destination_health=HealthcheckEvidence(status="skipped"),
        )
        return base_result.result(
            deploy_status="fail",
            post_deploy_status=post_deploy_result.post_deploy_status,
            post_deploy_result=post_deploy_result,
            runtime_identity_injected=True,
            runtime_source=runtime_source,
            error_message=post_deploy_result.error_message or "Odoo post-deploy failed.",
            error_code="post_deploy_failed",
        )

    if (
        post_deploy_phase == "restore"
        and generation is None
        and _restore_omits_website_bootstrap(normalized_override_record)
    ):
        # Restore payloads leave out website bootstrap, so the restored copy
        # still carries the source's canonical URL. Apply the deploy-phase
        # settings without another restore before verifying the target.
        with _failure_stage("post_deploy_setup_failed"):
            bootstrap_result = execute_odoo_post_deploy(
                control_plane_root=control_plane_root,
                record_store=record_store,
                request=OdooPostDeployRequest(
                    context=plan.context,
                    instance=plan.instance,
                    phase="deploy",
                ),
                artifact_id=artifact_id,
                release_website_settings=release_website_settings,
                restore_release_website_settings=restore_release_website_settings,
                release_operation=release_operation,
                rollback=rollback,
                run_destructive_restore=False,
                allow_historical_sender_contract=allow_historical_sender_contract,
                provider_effect_checkpoint=provider_effect_checkpoint,
            )
        post_deploy_evidence = PostDeployUpdateEvidence(
            attempted=True,
            status=bootstrap_result.post_deploy_status,
            detail=(
                bootstrap_result.error_message
                or "Odoo restore and deploy-phase website bootstrap completed after stable "
                "target replacement apply."
            ),
            evidence={
                **post_deploy_result.override_evidence,
                **{
                    f"deploy_phase_{key}": value
                    for key, value in bootstrap_result.override_evidence.items()
                },
                "deploy_phase_post_deploy_status": bootstrap_result.post_deploy_status,
            },
        )
        if bootstrap_result.post_deploy_status != "pass":
            _write_failed_deployment(
                record_store=record_store,
                ship_request=ship_request,
                deployment_record_id=deployment_record_id,
                started_at=started_at,
                resolved_target=resolved_target,
                runtime_source=runtime_source,
                runtime_identity=runtime_identity,
                post_deploy_update=post_deploy_evidence,
                destination_health=HealthcheckEvidence(status="skipped"),
            )
            return base_result.result(
                deploy_status="fail",
                post_deploy_status=bootstrap_result.post_deploy_status,
                post_deploy_result=bootstrap_result,
                runtime_identity_injected=True,
                runtime_source=runtime_source,
                error_message="Odoo deploy-phase post-deploy after restore failed: "
                + (bootstrap_result.error_message or "no detail"),
            )

    runtime_source["post_deploy_finished_at"] = utc_now_timestamp()
    if published_copy is not None:
        from control_plane.testing_copy_route import publish_testing_copy_route

        assert isinstance(record_store, PostgresRecordStore)
        assert provider_effect_checkpoint is not None
        try:
            publish_testing_copy_route(
                root=control_plane_root,
                store=record_store,
                identity=runtime_identity,
                checkpoint=provider_effect_checkpoint,
                operation_id=operation_id,
                lease_owner=operation_lease_owner,
            )
        except ValueError:
            _write_failed_deployment(
                record_store=record_store,
                ship_request=ship_request,
                deployment_record_id=deployment_record_id,
                started_at=started_at,
                resolved_target=resolved_target,
                runtime_source=runtime_source,
                runtime_identity=runtime_identity,
                post_deploy_update=post_deploy_evidence,
            )
            raise
    runtime_source["readiness_started_at"] = utc_now_timestamp()
    verification = verify_odoo_stable_readiness(
        base_url=base_url,
        probe_base_url=_target_origin_base_url(
            lane=lane, domains=target_record.domains, public_hosts=target_record.public_hosts
        )
        if target_record.public_hosts
        else "",
        health_url=health_url,
        verify_health=request.verify_health,
        verify_canonical=request.verify_canonical,
        verify_logo=request.verify_logo,
        timeout_seconds=health_timeout_seconds,
        retry_interval_seconds=ODOO_STABLE_TARGET_REPLACEMENT_VERIFY_RETRY_INTERVAL_SECONDS,
    )
    runtime_source["readiness_finished_at"] = utc_now_timestamp()
    health_status = verification.health_status
    canonical_status = verification.canonical_status
    logo_status = verification.logo_status
    if verification.error_message:
        destination_health = HealthcheckEvidence(
            verified=health_status == "pass",
            urls=(health_url,) if health_url else (),
            timeout_seconds=health_timeout_seconds if health_url else None,
            status="fail",
        )
        _write_failed_deployment(
            record_store=record_store,
            ship_request=ship_request,
            deployment_record_id=deployment_record_id,
            started_at=started_at,
            resolved_target=resolved_target,
            runtime_source=runtime_source,
            runtime_identity=runtime_identity,
            post_deploy_update=post_deploy_evidence,
            destination_health=destination_health,
        )
        return base_result.result(
            deploy_status="fail",
            post_deploy_status="pass",
            post_deploy_result=post_deploy_result,
            health_status=health_status if health_status == "pass" else "fail",
            canonical_status=canonical_status if canonical_status == "pass" else "fail",
            logo_status=logo_status if logo_status == "pass" else "fail",
            health_url=verification.evidence.health_url,
            canonical_url=verification.evidence.canonical_url,
            logo_urls=verification.evidence.logo_urls,
            verification_evidence=verification.evidence,
            runtime_identity_injected=True,
            runtime_source=runtime_source,
            error_message=verification.error_message,
        )

    if lane.odoo_data_policy.requires_runtime_identity:
        runtime_source["runtime_identity_started_at"] = utc_now_timestamp()
        destination_health = _verify_required_runtime_identity_evidence(
            health_url=health_url,
            timeout_seconds=health_timeout_seconds,
            expected_runtime_identity=runtime_identity,
        )
        runtime_source["runtime_identity_finished_at"] = utc_now_timestamp()
        if destination_health.runtime_identity_status != "match":
            error_message = "Odoo runtime identity verification failed: " + (
                destination_health.runtime_identity_detail
                or destination_health.runtime_identity_status
            )
            _write_failed_deployment(
                record_store=record_store,
                ship_request=ship_request,
                deployment_record_id=deployment_record_id,
                started_at=started_at,
                resolved_target=resolved_target,
                runtime_source=runtime_source,
                runtime_identity=runtime_identity,
                post_deploy_update=post_deploy_evidence,
                destination_health=destination_health,
            )
            return base_result.result(
                deploy_status="fail",
                post_deploy_status="pass",
                post_deploy_result=post_deploy_result,
                health_status="fail",
                canonical_status=canonical_status,
                logo_status=logo_status,
                health_url=verification.evidence.health_url,
                canonical_url=verification.evidence.canonical_url,
                logo_urls=verification.evidence.logo_urls,
                verification_evidence=verification.evidence,
                runtime_identity_injected=True,
                runtime_source=runtime_source,
                error_message=error_message,
            )
    else:
        destination_health = HealthcheckEvidence(
            verified=request.verify_health,
            urls=(health_url,) if request.verify_health and health_url else (),
            timeout_seconds=health_timeout_seconds
            if request.verify_health and health_url
            else None,
            status=health_status,
        )
    finished_at = utc_now_timestamp()
    final_runtime_identity = runtime_identity.model_copy(update={"deployed_at": finished_at})
    if before_records_commit is not None:
        before_records_commit()
    completing_fresh_restore = bool(
        generation is not None
        and not generation.completed_at
        and request.data_source_mode == "upstream_restore"
    )
    if completing_fresh_restore and any(
        post_deploy_evidence.evidence.get(f"post_deploy_readback_{key}") != "true"
        for key in (
            "testing_copy_sanitized",
            "integration_readback_ok",
            "odoo_restore_completed",
        )
    ):
        raise OdooTargetReplacementStageError(
            "fresh_testing_restore_unverified",
            "This generation has no completed sanitized-copy restore evidence.",
        )
    deployment_record = build_deployment_record(
        request=ship_request,
        record_id=deployment_record_id,
        deployment_id="control-plane-dokploy",
        deployment_status="pass",
        started_at=started_at,
        finished_at=finished_at,
        resolved_target=resolved_target,
        runtime_source=runtime_source,
        runtime_identity=final_runtime_identity,
        post_deploy_update=post_deploy_evidence,
        destination_health=destination_health,
    )
    record_store.write_deployment_record(deployment_record)
    record_store.write_environment_inventory(
        build_environment_inventory(deployment_record=deployment_record, updated_at=finished_at)
    )
    if completing_fresh_restore:
        assert generation is not None
        writer = getattr(record_store, "write_fresh_odoo_testing_generation")
        writer(generation.model_copy(update={"completed_at": finished_at}))
    with _failure_stage("release_tuple_mint_failed"):
        release_tuple_id = _write_release_tuple_from_deployment(
            record_store=record_store,
            deployment_record=deployment_record,
            artifact_manifest=artifact_manifest,
            minted_at=finished_at,
        )
    return base_result.result(
        deploy_status="pass",
        release_tuple_id=release_tuple_id,
        post_deploy_status="pass",
        post_deploy_result=post_deploy_result,
        health_status=health_status,
        canonical_status=canonical_status,
        logo_status=logo_status,
        health_url=verification.evidence.health_url,
        canonical_url=verification.evidence.canonical_url,
        logo_urls=verification.evidence.logo_urls,
        verification_evidence=verification.evidence,
        runtime_identity_injected=True,
        runtime_source=runtime_source,
    )


def _write_release_tuple_from_deployment(
    *,
    record_store: OdooStableTargetReplacementStore,
    deployment_record: DeploymentRecord,
    artifact_manifest: ArtifactIdentityManifest,
    minted_at: str,
) -> str:
    if not control_plane_release_tuples.should_mint_release_tuple_for_channel(
        deployment_record.instance
    ):
        return ""
    release_tuple = control_plane_release_tuples.build_release_tuple_record_from_artifact_manifest(
        context_name=deployment_record.context,
        channel_name=deployment_record.instance,
        artifact_manifest=artifact_manifest,
        deployment_record_id=deployment_record.record_id,
        minted_at=minted_at,
    )
    record_store.write_release_tuple_record(release_tuple)
    return release_tuple.tuple_id
