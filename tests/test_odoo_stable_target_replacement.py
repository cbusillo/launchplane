import base64
import json
import os
from urllib.parse import urlsplit
import unittest
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import Mock, patch

import click
import yaml

from control_plane import dokploy as control_plane_dokploy
from control_plane.integration_readback import web_held_until_integration_readback
from control_plane.odoo_instance_overrides import LAUNCHPLANE_INSTANCE_OVERRIDES_REQUIRED_ENV_KEY
from control_plane.odoo_instance_overrides import LAUNCHPLANE_WEBSITE_BOOTSTRAP_REQUIRED_ENV_KEY
from control_plane.odoo_instance_overrides import ODOO_INSTANCE_OVERRIDES_PAYLOAD_ENV_KEY
from control_plane.contracts.artifact_identity import (
    ArtifactBuildFlags,
    ArtifactImageReference,
    ArtifactIdentityManifest,
)
from control_plane.contracts.odoo_post_deploy_payload import OdooPostDeployPayload
from control_plane.contracts.backup_gate_record import BackupGateRecord
from control_plane.contracts.deployment_record import DeploymentRecord
from control_plane.contracts.dokploy_target_id_record import DokployTargetIdRecord
from control_plane.contracts.dokploy_target_record import DokployTargetRecord
from control_plane.contracts.environment_inventory import EnvironmentInventory
from control_plane.contracts.odoo_instance_override_record import OdooAddonSettingOverride
from control_plane.contracts.odoo_instance_override_record import OdooInstanceOverrideRecord
from control_plane.contracts.odoo_instance_override_record import OdooConfigParameterOverride
from control_plane.contracts.odoo_instance_override_record import (
    OdooOverrideValue,
    OdooOverrideApplyResult,
)
from control_plane.contracts.odoo_instance_override_record import OdooWebsiteBootstrapPayload
from control_plane.contracts.product_profile_record import (
    LaunchplaneProductProfileRecord,
    ProductExpectedConfigProfile,
    ProductImageProfile,
    ProductLaneProfile,
    ProductOdooLaneDataPolicy,
    ProductOdooPrelaunchRebuildPolicy,
    ProductPreviewProfile,
    ProductRuntimeConfigRequirement,
    ProductLaneHealthMonitoringPolicy,
    ProductSecretConfigRequirement,
)
from control_plane.contracts.promotion_record import (
    ArtifactIdentityReference,
    DeploymentEvidence,
    HealthcheckEvidence,
)
from control_plane.contracts.runtime_identity import RuntimeIdentity
from control_plane.contracts.runtime_environment_record import RuntimeEnvironmentRecord
from control_plane.contracts.runtime_key_safety_policy import (
    RuntimeKeySafetyPolicyRecord,
    RuntimeSecretSafetyRule,
)
from control_plane.contracts.secret_record import SecretBinding, SecretRecord
from control_plane.contracts.odoo_stable_target_replacement import (
    ODOO_TARGET_REPLACEMENT_PLAN_BLOCKER_CODES,
    OdooStableTargetReplacementApplyRequest,
    OdooStableTargetReplacementApplyResult,
    OdooStableTargetReplacementRequest,
)
from control_plane.dokploy import JsonObject, JsonValue
from control_plane import runtime_platform_credentials
from control_plane import secrets as control_plane_secrets
from control_plane.storage.postgres import PostgresRecordStore
from control_plane.runtime_environments import SiteRuntimeEnvironment
from control_plane.odoo_testing_restore import FreshOdooTestingGeneration
from control_plane.workflows.odoo_prod_backup_gate import (
    BACKUP_GATE_SOURCE,
    BACKUP_VERIFICATION_SOURCE,
)
from control_plane.workflows.odoo_post_deploy import (
    OdooPostDeployResult,
    _prefix_post_deploy_readback_evidence,
    execute_odoo_post_deploy,
)
from control_plane.durable_operation_authorization import DurableOperationAuthorizationDeniedError
from control_plane.product_reconcile import (
    PLAN_BLOCKER_DESCRIPTIONS,
)
from control_plane.workflows.odoo_stable_operation_worker import _unexpected_error_code
from control_plane.contracts.odoo_target_replacement_failures import (
    DEPLOY_BLOCKED_DESCRIPTIONS,
    OdooProviderEffectUncertainError,
    deploy_blocked_code,
    deploy_blocked_code_for_runtime_error,
    deploy_failure_description,
)
from control_plane.operation_status_read import safe_operation_error_code
from control_plane.workflows.odoo_stable_target_replacement import (
    ODOO_OVERRIDE_READ_MAX_BYTES,
    ODOO_OVERRIDE_READ_MAX_KEYS,
    _override_environment_keys,
    _render_replacement_compose,
    OdooStableTargetReplacementPlan,
    DokployRequest,
    TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE,
    TARGET_REPLACEMENT_DESTRUCTIVE_RESTORE,
    OdooTargetReplacementStageError,
    _deploy_step_failure,
    _failure_stage,
    _read_lane,
    build_odoo_stable_target_replacement_plan,
    execute_odoo_stable_target_replacement_apply,
    _target_health_url,
    _verify_required_runtime_identity_evidence,
)
from control_plane.workflows.runtime_identity_health import (
    HealthcheckPass,
    RuntimeIdentityHealthcheckError,
)
from control_plane.workflows.odoo_verification import (
    OdooVerificationEvidence,
    OdooVerificationResult,
)


_DATABASE_ENV = {
    "ODOO_DB_NAME": "test_db",
    "ODOO_DB_USER": "test_user",
    "ODOO_DB_PASSWORD": "test_password",
}
_DATABASE_ENV_LINES = tuple(f"{key}={value}" for key, value in _DATABASE_ENV.items())


def _site_environment(values: dict[str, str]) -> SiteRuntimeEnvironment:
    """The cm/testing site's records: ``values`` over its database and volume settings.

    ``values`` itself is the delivered mapping, so a test can change it after the plan.
    """
    for key, value in (
        _DATABASE_ENV
        | {
            "ODOO_DATA_VOLUME": "cm_testing_odoo_data",
            "ODOO_LOG_VOLUME": "cm_testing_odoo_logs",
            "ODOO_DB_VOLUME": "cm_testing_odoo_db",
        }
    ).items():
        values.setdefault(key, value)
    return SiteRuntimeEnvironment(values=values, secret_keys=frozenset())


_UPSTREAM_RESTORE_ENV = {
    "DATA_WORKFLOW_SSH_DIR": "/fixture/restore-ssh",
    "ODOO_FILESTORE_PATH": "/volumes/data/filestore",
    "ODOO_UPSTREAM_HOST": "source.example.test",
    "ODOO_UPSTREAM_USER": "restore",
    "ODOO_UPSTREAM_DB_NAME": "source_db",
    "ODOO_UPSTREAM_DB_USER": "odoo",
    "ODOO_UPSTREAM_FILESTORE_PATH": "/srv/odoo/filestore",
    "OPENUPGRADE_ENABLED": "true",
    "OPENUPGRADE_TARGET_VERSION": "19.0",
    "OPENUPGRADE_SCRIPTS_PATH": "/opt/openupgrade/scripts",
}


def _opw_website_override_record() -> OdooInstanceOverrideRecord:
    return OdooInstanceOverrideRecord(
        context="opw",
        instance="prod",
        source_label="test",
        config_parameters=(),
        website_bootstrap=OdooWebsiteBootstrapPayload(
            tenant="opw",
            name="Outboard Parts Warehouse",
            canonical_url="https://opw-prod.shinycomputers.com",
            homepage_url="/shop",
            logo_path="addons/opw_custom/static/src/img/logo.png",
            logo_alt="Outboard Parts Warehouse",
        ),
        updated_at="2026-09-28T00:00:00Z",
    )


class _Store:
    def __init__(
        self,
        *,
        profile: LaunchplaneProductProfileRecord | None = None,
        target_record: DokployTargetRecord | None = None,
        target_id_record: DokployTargetIdRecord | None = None,
        inventory: EnvironmentInventory | None = None,
        artifact_manifest: ArtifactIdentityManifest | None = None,
        artifact_manifests: tuple[ArtifactIdentityManifest, ...] = (),
        odoo_instance_override_record: OdooInstanceOverrideRecord | None = None,
        runtime_environment_records: tuple[RuntimeEnvironmentRecord, ...] | None = None,
    ) -> None:
        self.backup_records: dict[str, BackupGateRecord] = {}
        self.profile = profile or _profile()
        self.target_record = target_record
        self.target_id_record = target_id_record
        self.inventory = inventory
        self.artifact_manifests = {
            manifest.artifact_id: manifest
            for manifest in (artifact_manifests or (artifact_manifest or _artifact_manifest(),))
        }
        self.deployment_records: list[DeploymentRecord] = []
        self.environment_inventories: list[EnvironmentInventory] = []
        self.release_tuples: list[object] = []
        self.fresh_generation: FreshOdooTestingGeneration | None = None
        self.last_provider_env: dict[str, str] = {}
        self.secret_bindings: tuple[SecretBinding, ...] = ()
        self.secret_records: tuple[SecretRecord, ...] = ()
        self.runtime_key_safety_policy_records: tuple[RuntimeKeySafetyPolicyRecord, ...] = ()
        self.odoo_instance_override_record = odoo_instance_override_record
        self.runtime_environment_records = (
            runtime_environment_records
            if runtime_environment_records is not None
            else _runtime_environment_records_for_profile(self.profile)
        )

    def write_backup_gate_record(self, record: BackupGateRecord) -> None:
        self.backup_records[record.record_id] = record

    def read_backup_gate_record(self, record_id: str) -> BackupGateRecord:
        if record_id not in self.backup_records:
            raise FileNotFoundError(record_id)
        return self.backup_records[record_id]

    def list_product_profile_records(self) -> tuple[LaunchplaneProductProfileRecord, ...]:
        return (self.profile,)

    def read_product_profile_record(self, product: str) -> LaunchplaneProductProfileRecord:
        if product != self.profile.product:
            raise FileNotFoundError(product)
        return self.profile

    def read_dokploy_target_record(
        self, *, context_name: str, instance_name: str
    ) -> DokployTargetRecord:
        if self.target_record is None:
            raise FileNotFoundError(f"{context_name}/{instance_name}")
        return self.target_record

    def read_dokploy_target_id_record(
        self, *, context_name: str, instance_name: str
    ) -> DokployTargetIdRecord:
        if self.target_id_record is None:
            raise FileNotFoundError(f"{context_name}/{instance_name}")
        return self.target_id_record

    def read_environment_inventory(
        self, *, context_name: str, instance_name: str
    ) -> EnvironmentInventory:
        if self.inventory is None:
            raise FileNotFoundError(f"{context_name}/{instance_name}")
        return self.inventory

    def read_artifact_manifest(self, artifact_id: str) -> ArtifactIdentityManifest:
        if artifact_id not in self.artifact_manifests:
            raise FileNotFoundError(artifact_id)
        return self.artifact_manifests[artifact_id]

    def read_odoo_instance_override_record(
        self, *, context_name: str, instance_name: str
    ) -> OdooInstanceOverrideRecord:
        if self.odoo_instance_override_record is None:
            raise FileNotFoundError(f"{context_name}/{instance_name}")
        return self.odoo_instance_override_record

    def list_runtime_environment_records(
        self, *, context_name: str = "", instance_name: str = ""
    ) -> tuple[RuntimeEnvironmentRecord, ...]:
        return tuple(
            record
            for record in self.runtime_environment_records
            if (not context_name or record.context == context_name)
            and (not instance_name or record.instance == instance_name)
        )

    def write_deployment_record(self, record: DeploymentRecord) -> None:
        self.deployment_records.append(record)

    def write_environment_inventory(self, record: EnvironmentInventory) -> None:
        self.environment_inventories.append(record)

    def write_odoo_instance_override_record(
        self,
        record: OdooInstanceOverrideRecord,
        *,
        expected_record: OdooInstanceOverrideRecord | None = None,
    ) -> None:
        self.odoo_instance_override_record = record

    def update_odoo_instance_override_apply_result(
        self,
        *,
        context_name: str,
        instance_name: str,
        last_apply: OdooOverrideApplyResult,
        updated_at: str,
        source_label: str,
        preserve_website_settings: bool = False,
    ) -> OdooInstanceOverrideRecord:
        record = self.read_odoo_instance_override_record(
            context_name=context_name, instance_name=instance_name
        ).model_copy(update={"last_apply": last_apply, "updated_at": updated_at})
        self.odoo_instance_override_record = record
        return record

    def write_release_tuple_record(self, record: object) -> None:
        self.release_tuples.append(record)

    def write_fresh_odoo_testing_generation(self, record: FreshOdooTestingGeneration) -> None:
        self.fresh_generation = record

    def list_secret_records(
        self,
        *,
        integration: str = "",
        context_name: str = "",
        instance_name: str = "",
        limit: int | None = None,
    ) -> tuple[SecretRecord, ...]:
        records = tuple(
            record
            for record in self.secret_records
            if (not integration or record.integration == integration)
            and (not context_name or record.context == context_name)
            and (not instance_name or record.instance == instance_name)
        )
        return records[:limit] if limit is not None else records

    def list_secret_bindings(
        self,
        *,
        integration: str = "",
        context_name: str = "",
        instance_name: str = "",
        limit: int | None = None,
    ) -> tuple[SecretBinding, ...]:
        records = tuple(
            binding
            for binding in self.secret_bindings
            if (not integration or binding.integration == integration)
            and (not context_name or binding.context == context_name)
            and (not instance_name or binding.instance == instance_name)
        )
        return records[:limit] if limit is not None else records

    def list_runtime_key_safety_policy_records(
        self,
        *,
        status: str = "",
        limit: int | None = None,
    ) -> tuple[RuntimeKeySafetyPolicyRecord, ...]:
        records = tuple(
            record
            for record in self.runtime_key_safety_policy_records
            if not status or record.status == status
        )
        return records[:limit] if limit is not None else records


def _profile(driver_id: str = "odoo") -> LaunchplaneProductProfileRecord:
    return LaunchplaneProductProfileRecord(
        product="odoo-tenant-cm",
        display_name="Odoo CM",
        repository="cbusillo/odoo-tenant-cm",
        driver_id=driver_id,
        image=ProductImageProfile(repository="ghcr.io/cbusillo/odoo-tenant-cm"),
        runtime_port=8069,
        health_path="/web/health",
        lanes=(
            ProductLaneProfile(
                instance="testing",
                context="cm",
                health_monitoring=ProductLaneHealthMonitoringPolicy(checks=()),
            ),
        ),
        preview=ProductPreviewProfile(enabled=True, context="cm"),
        expected_config=ProductExpectedConfigProfile(
            runtime_environment_keys=tuple(
                ProductRuntimeConfigRequirement(key=key)
                for key in (
                    "ODOO_DB_NAME",
                    "ODOO_DB_USER",
                    "ODOO_DB_PASSWORD",
                    "ODOO_WORKERS",
                    "ODOO_DATA_VOLUME",
                    "ODOO_LOG_VOLUME",
                    "ODOO_DB_VOLUME",
                    "ODOO_WEB_COMMAND",
                )
            ),
        ),
        updated_at="2026-05-09T00:00:00Z",
        source="test",
    )


def _runtime_environment_records_for_profile(
    profile: LaunchplaneProductProfileRecord,
) -> tuple[RuntimeEnvironmentRecord, ...]:
    lane = profile.lanes[0]
    volume_prefix = f"{lane.context}_{lane.instance}"
    return (
        RuntimeEnvironmentRecord(
            scope="instance",
            context=lane.context,
            instance=lane.instance,
            env={
                **_DATABASE_ENV,
                "ODOO_DATA_VOLUME": f"{volume_prefix}_odoo_data",
                "ODOO_LOG_VOLUME": f"{volume_prefix}_odoo_logs",
                "ODOO_DB_VOLUME": f"{volume_prefix}_odoo_db",
                **(
                    _UPSTREAM_RESTORE_ENV
                    if lane.odoo_prelaunch_rebuild.data_source_mode == "upstream_restore"
                    else {}
                ),
            },
            updated_at="2026-07-25T00:00:00Z",
            source_label="test",
        ),
    )


def _profile_with_runtime_secret(
    *, binding_key: str = "ODOO_DB_PASSWORD"
) -> LaunchplaneProductProfileRecord:
    return _profile().model_copy(
        update={
            "expected_config": ProductExpectedConfigProfile(
                runtime_environment_keys=_profile().expected_config.runtime_environment_keys,
                managed_secret_bindings=(
                    ProductSecretConfigRequirement(
                        binding_key=binding_key,
                        context="cm",
                        instance="testing",
                    ),
                ),
            )
        }
    )


class OdooStableTargetReplacementLaneTests(unittest.TestCase):
    def test_legacy_profile_with_ambiguous_instance_fails_closed(self) -> None:
        profile = _profile().model_copy(
            update={
                "lanes": (
                    ProductLaneProfile(instance="prod", context="cm"),
                    ProductLaneProfile(instance="prod", context="cm-website"),
                )
            }
        )

        with self.assertRaisesRegex(click.ClickException, "multiple stable lanes"):
            _read_lane(profile=profile, instance="prod")


def _verification_result() -> OdooVerificationResult:
    return OdooVerificationResult(
        health_status="pass",
        canonical_status="pass",
        logo_status="pass",
        evidence=OdooVerificationEvidence(
            base_url="https://cm-testing.shinycomputers.com",
            health_url="https://cm-testing.shinycomputers.com/launchplane/health",
            canonical_url="https://cm-testing.shinycomputers.com",
            logo_urls=("https://cm-testing.shinycomputers.com/web/image/website/1/logo",),
        ),
    )


def _matching_runtime_identity_healthcheck(
    *, expected_runtime_identity: RuntimeIdentity, **_: object
) -> HealthcheckPass:
    return HealthcheckPass(
        payload={"runtime_identity": expected_runtime_identity.model_dump(mode="json")}
    )


def _opw_profile_with_prelaunch_policy(*, enabled: bool) -> LaunchplaneProductProfileRecord:
    return LaunchplaneProductProfileRecord(
        product="odoo-tenant-opw",
        display_name="Odoo OPW",
        repository="cbusillo/odoo-tenant-opw",
        driver_id="odoo",
        image=ProductImageProfile(repository="ghcr.io/cbusillo/odoo-tenant-opw"),
        runtime_port=8069,
        health_path="/web/health",
        expected_config=ProductExpectedConfigProfile(
            runtime_environment_keys=(
                *_profile().expected_config.runtime_environment_keys,
                *(ProductRuntimeConfigRequirement(key=key) for key in _UPSTREAM_RESTORE_ENV),
            ),
        ),
        lanes=(
            ProductLaneProfile(
                instance="prod",
                context="opw",
                odoo_prelaunch_rebuild=ProductOdooPrelaunchRebuildPolicy(
                    enabled=enabled,
                    approval_issue_url="https://github.com/cbusillo/launchplane/issues/573"
                    if enabled
                    else "",
                    data_source_mode="upstream_restore",
                    confirmation="restore opw upstream" if enabled else "",
                    expected_target_name="opw-prod" if enabled else "",
                    expected_domains=("opw-prod.shinycomputers.com",) if enabled else (),
                ),
                odoo_data_policy=ProductOdooLaneDataPolicy(
                    data_authority="restorable" if enabled else "unknown",
                    allowed_rebuild_sources=("upstream_restore",) if enabled else (),
                    upstream_source="odoo-tenant-opw/opw/prod-upstream" if enabled else "",
                ),
                base_url="https://opw-prod.shinycomputers.com",
            ),
        ),
        updated_at="2026-05-10T00:00:00Z",
        source="test",
    )


def _target_record(target_type: str = "compose") -> DokployTargetRecord:
    return DokployTargetRecord(
        context="cm",
        instance="testing",
        project_name="odoo",
        target_type=target_type,  # type: ignore[arg-type]
        target_name="cm-testing",
        domains=("cm-testing.shinycomputers.com",),
        updated_at="2026-05-09T00:00:00Z",
    )


def _opw_target_record() -> DokployTargetRecord:
    return DokployTargetRecord(
        context="opw",
        instance="prod",
        project_name="odoo",
        target_type="compose",
        target_name="opw-prod",
        domains=("opw-prod.shinycomputers.com",),
        updated_at="2026-05-10T00:00:00Z",
    )


def _opw_target_record_with_stale_domain() -> DokployTargetRecord:
    return DokployTargetRecord(
        context="opw",
        instance="prod",
        project_name="odoo",
        target_type="compose",
        target_name="opw-prod",
        domains=("openwater.pro",),
        updated_at="2026-05-10T00:00:00Z",
    )


def _opw_target_id_record() -> DokployTargetIdRecord:
    return DokployTargetIdRecord(
        context="opw",
        instance="prod",
        target_id="compose-opw-prod",
        updated_at="2026-05-10T00:00:00Z",
    )


def _target_id_record() -> DokployTargetIdRecord:
    return DokployTargetIdRecord(
        context="cm",
        instance="testing",
        target_id="compose-cm-testing",
        updated_at="2026-05-09T00:00:00Z",
    )


def _inventory() -> EnvironmentInventory:
    return EnvironmentInventory(
        context="cm",
        instance="testing",
        artifact_identity=ArtifactIdentityReference(artifact_id="artifact-cm-testing"),
        source_git_ref="abc1234",
        deploy=DeploymentEvidence(
            status="pass",
            target_type="compose",
            target_name="cm-testing",
            deploy_mode="dokploy-compose-api",
        ),
        updated_at="2026-05-09T00:00:00Z",
        deployment_record_id="deployment-cm-testing",
    )


def _artifact_manifest(
    *,
    artifact_id: str = "artifact-cm-testing",
    source_commit: str = "abc1234",
    digest: str = "sha256:artifact",
    image_repository: str = "ghcr.io/cbusillo/odoo-tenant-cm",
    odoo_install_modules: tuple[str, ...] = (
        "launchplane_settings",
        "disable_odoo_online",
    ),
) -> ArtifactIdentityManifest:
    return ArtifactIdentityManifest(
        artifact_id=artifact_id,
        source_commit=source_commit,
        enterprise_base_digest="sha256:enterprise",
        odoo_install_modules=odoo_install_modules,
        image=ArtifactImageReference(
            repository=image_repository,
            digest=digest,
            tags=("testing",),
        ),
    )


def _request(path: str, query: object | None = None, **_: object) -> JsonValue:
    if path == "/api/domain.byComposeId" and query == {"composeId": "compose-cm-testing"}:
        return [{"host": "cm-testing.shinycomputers.com", "domainId": "domain-cm"}]
    if path == "/api/domain.byComposeId" and query == {"composeId": "compose-opw-prod"}:
        return [{"host": "opw-prod.shinycomputers.com", "domainId": "domain-opw"}]
    return []


class OdooStableTargetReplacementTests(unittest.TestCase):
    def test_lost_provider_response_holds_only_release_callers_and_keeps_lineage(self) -> None:
        for hold_uncertain_effects in (False, True):
            with self.subTest(hold_uncertain_effects=hold_uncertain_effects):
                store = _Store(
                    target_record=_target_record(),
                    target_id_record=_target_id_record(),
                    inventory=_inventory(),
                )
                checkpoint = Mock()
                with (
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                        return_value=("host", "token"),
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                        return_value={
                            "name": "cm-testing",
                            "env": "\n".join(
                                (
                                    *_DATABASE_ENV_LINES,
                                    "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                                    "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                                    "ODOO_DB_VOLUME=cm_testing_odoo_db",
                                )
                            ),
                        },
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                        return_value={"deploymentId": "deploy-123", "status": "success"},
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                        return_value=_site_environment({}),
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source",
                        side_effect=click.ClickException(
                            "Provider response was lost after the write."
                        ),
                    ),
                ):

                    def apply() -> object:
                        return execute_odoo_stable_target_replacement_apply(
                            control_plane_root=Path("."),
                            record_store=store,
                            request=OdooStableTargetReplacementApplyRequest(
                                product=store.profile.product, instance="testing"
                            ),
                            dokploy_request=_request,
                            provider_effect_checkpoint=checkpoint,
                            hold_uncertain_effects=hold_uncertain_effects,
                        )

                    if hold_uncertain_effects:
                        with self.assertRaises(OdooProviderEffectUncertainError):
                            apply()
                    else:
                        result = cast(OdooStableTargetReplacementApplyResult, apply())
                        self.assertEqual(result.deploy_status, "fail")
                checkpoint.assert_called_once()
                self.assertEqual(store.deployment_records[-1].deploy.status, "fail")
                self.assertEqual(
                    store.deployment_records[-1].runtime_source.get("provider_outcome"),
                    "uncertain" if hold_uncertain_effects else None,
                )
                self.assertEqual(store.environment_inventories, [])

    def test_required_runtime_identity_evidence_records_exact_match(self) -> None:
        expected_runtime_identity = RuntimeIdentity(
            product="odoo-tenant-cm",
            context="cm",
            instance="testing",
            deployment_record_id="deployment-current",
            artifact_id="artifact-current",
            source_git_ref="abc1234",
        )

        with patch(
            "control_plane.workflows.odoo_stable_target_replacement.wait_for_runtime_identity_healthcheck_with_retry",
            side_effect=_matching_runtime_identity_healthcheck,
        ):
            evidence = _verify_required_runtime_identity_evidence(
                health_url="https://cm-testing.example.com/launchplane/health",
                timeout_seconds=30,
                expected_runtime_identity=expected_runtime_identity,
            )

        self.assertEqual(evidence.status, "pass")
        self.assertEqual(evidence.runtime_identity_status, "match")
        self.assertEqual(evidence.observed_runtime_identity, expected_runtime_identity)

    def test_required_runtime_identity_evidence_fails_closed_on_mismatch(self) -> None:
        expected_runtime_identity = RuntimeIdentity(
            product="odoo-tenant-cm",
            context="cm",
            instance="testing",
            deployment_record_id="deployment-current",
            artifact_id="artifact-current",
            source_git_ref="abc1234",
        )
        observed_runtime_identity = expected_runtime_identity.model_copy(
            update={"deployment_record_id": "deployment-stale"}
        )

        with patch(
            "control_plane.workflows.odoo_stable_target_replacement.wait_for_runtime_identity_healthcheck_with_retry",
            side_effect=RuntimeIdentityHealthcheckError(
                "runtime identity mismatch",
                healthcheck_pass=HealthcheckPass(
                    payload={"runtime_identity": observed_runtime_identity.model_dump(mode="json")}
                ),
            ),
        ):
            evidence = _verify_required_runtime_identity_evidence(
                health_url="https://cm-testing.example.com/launchplane/health",
                timeout_seconds=30,
                expected_runtime_identity=expected_runtime_identity,
            )

        self.assertEqual(evidence.status, "fail")
        self.assertEqual(evidence.runtime_identity_status, "mismatch")
        self.assertIn("deployment_record_id", evidence.runtime_identity_detail)
        self.assertEqual(evidence.observed_runtime_identity, observed_runtime_identity)

    def test_required_runtime_identity_evidence_records_unverifiable_timeout(self) -> None:
        expected_runtime_identity = RuntimeIdentity(
            product="odoo-tenant-cm",
            context="cm",
            instance="testing",
            deployment_record_id="deployment-current",
            artifact_id="artifact-current",
            source_git_ref="abc1234",
        )

        with patch(
            "control_plane.workflows.odoo_stable_target_replacement.wait_for_runtime_identity_healthcheck_with_retry",
            side_effect=RuntimeIdentityHealthcheckError("healthcheck timed out"),
        ):
            evidence = _verify_required_runtime_identity_evidence(
                health_url="https://cm-testing.example.com/launchplane/health",
                timeout_seconds=30,
                expected_runtime_identity=expected_runtime_identity,
            )

        self.assertEqual(evidence.status, "fail")
        self.assertEqual(evidence.runtime_identity_status, "unverifiable")
        self.assertIn("healthcheck timed out", evidence.runtime_identity_detail)

    def test_apply_rejects_disabled_health_when_runtime_identity_is_required(self) -> None:
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
        )

        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env"
            ) as update_env,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ) as trigger_deployment,
        ):
            with self.assertRaisesRegex(
                click.ClickException,
                "requires health verification when the lane requires runtime identity",
            ):
                execute_odoo_stable_target_replacement_apply(
                    control_plane_root=Path("."),
                    record_store=store,
                    request=OdooStableTargetReplacementApplyRequest(
                        product="odoo-tenant-cm",
                        instance="testing",
                        verify_health=False,
                    ),
                    dokploy_request=cast(DokployRequest, _request),
                )

        self.assertEqual(store.deployment_records, [])
        self.assertEqual(store.environment_inventories, [])
        update_env.assert_not_called()
        trigger_deployment.assert_not_called()

    def test_build_plan_allows_issue_backed_opw_upstream_restore_policy(self) -> None:
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "opw-prod",
                    "sourceType": "raw",
                    "composePath": "docker-compose.yml",
                    "composeFile": "services: {}",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                            "ODOO_WEB_COMMAND=/odoo/odoo-bin",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-opw", "status": "success"},
            ),
        ):
            plan = build_odoo_stable_target_replacement_plan(
                control_plane_root=Path("."),
                record_store=_Store(
                    profile=_opw_profile_with_prelaunch_policy(enabled=True),
                    target_record=_opw_target_record(),
                    target_id_record=_opw_target_id_record(),
                ),
                request=OdooStableTargetReplacementRequest(
                    product="odoo-tenant-opw",
                    instance="prod",
                    allow_empty_data=True,
                    data_source_mode="upstream_restore",
                    confirmation="restore opw upstream",
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(plan.plan_status, "ready")
        self.assertTrue(plan.allow_empty_data)
        self.assertEqual(plan.data_source_mode, "upstream_restore")
        self.assertEqual(
            plan.approval_issue_url,
            "https://github.com/cbusillo/launchplane/issues/573",
        )

    def test_build_plan_proves_prelaunch_domain_from_live_target(self) -> None:
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "opw-prod",
                    "sourceType": "raw",
                    "composePath": "docker-compose.yml",
                    "composeFile": "services: {}",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-opw", "status": "success"},
            ),
        ):
            plan = build_odoo_stable_target_replacement_plan(
                control_plane_root=Path("."),
                record_store=_Store(
                    profile=_opw_profile_with_prelaunch_policy(enabled=True),
                    target_record=_opw_target_record_with_stale_domain(),
                    target_id_record=_opw_target_id_record(),
                ),
                request=OdooStableTargetReplacementRequest(
                    product="odoo-tenant-opw",
                    instance="prod",
                    allow_empty_data=True,
                    data_source_mode="upstream_restore",
                    confirmation="restore opw upstream",
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(plan.plan_status, "ready")
        self.assertEqual(
            plan.expected_domain_hosts,
            ("opw-prod.shinycomputers.com",),
        )

    def test_restore_plan_requires_lane_declarations_for_recorded_migration_settings(self) -> None:
        for omitted_key, problem in (
            ("OPENUPGRADE_ENABLED", "declaration"),
            ("ODOO_UPSTREAM_HOST", "declaration"),
            ("ODOO_FILESTORE_PATH", "declaration"),
            ("ODOO_UPSTREAM_HOST", "value"),
            ("ODOO_FILESTORE_PATH", "use_default"),
            ("", "complete"),
        ):
            with self.subTest(omitted_key=omitted_key, problem=problem):
                profile = _opw_profile_with_prelaunch_policy(enabled=True)
                if problem in {"declaration", "use_default"}:
                    profile = profile.model_copy(
                        update={
                            "expected_config": ProductExpectedConfigProfile(
                                runtime_environment_keys=(
                                    *(
                                        requirement
                                        for requirement in profile.expected_config.runtime_environment_keys
                                        if requirement.key != omitted_key
                                    ),
                                    ProductRuntimeConfigRequirement(
                                        key=omitted_key, context="other", instance="testing"
                                    ),
                                )
                            )
                        }
                    )
                store = _Store(
                    profile=profile,
                    target_record=_opw_target_record(),
                    target_id_record=_opw_target_id_record(),
                )
                if problem == "value":
                    store.runtime_environment_records = tuple(
                        record.model_copy(update={"env": record.env | {omitted_key: ""}})
                        for record in store.runtime_environment_records
                    )
                elif problem == "use_default":
                    store.runtime_environment_records = tuple(
                        record.model_copy(
                            update={
                                "env": {k: v for k, v in record.env.items() if k != omitted_key}
                            }
                        )
                        for record in store.runtime_environment_records
                    )
                with (
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                        return_value=("host", "token"),
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                        return_value={
                            "name": "opw-prod",
                            "env": "\n".join(_DATABASE_ENV_LINES),
                        },
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                        return_value={"deploymentId": "deploy-opw", "status": "success"},
                    ),
                ):
                    plan = build_odoo_stable_target_replacement_plan(
                        control_plane_root=Path("."),
                        record_store=store,
                        request=OdooStableTargetReplacementRequest(
                            product=profile.product,
                            instance="prod",
                            allow_empty_data=True,
                            data_source_mode="upstream_restore",
                            confirmation="restore opw upstream",
                        ),
                        dokploy_request=_request,
                    )
                self.assertEqual(
                    plan.plan_status,
                    "blocked" if problem in {"declaration", "value"} else "ready",
                )
                if problem in {"declaration", "value"}:
                    self.assertIn(omitted_key, "; ".join(plan.blockers))
                self.assertEqual(store.deployment_records, [])
                self.assertEqual(store.environment_inventories, [])

    def test_plan_reports_invalid_override_without_disclosing_values(self) -> None:
        override_values = {
            "shop_url_key": "private-live-store",
            "api_token": "private-token",
            "webhook_key": "private-webhook",
            "api_version": "2026-01",
        }
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            odoo_instance_override_record=OdooInstanceOverrideRecord(
                context="cm",
                instance="testing",
                addon_settings=tuple(
                    OdooAddonSettingOverride(
                        addon="shopify",
                        setting=key,
                        value=OdooOverrideValue(source="literal", value=value),
                    )
                    for key, value in override_values.items()
                ),
                updated_at="2026-06-13T18:00:00Z",
            ),
        )
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={"name": "cm-testing", "env": "\n".join(_DATABASE_ENV_LINES)},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
        ):
            plan = build_odoo_stable_target_replacement_plan(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementRequest(
                    product=store.profile.product, instance="testing"
                ),
                dokploy_request=_request,
            )
        self.assertEqual(plan.plan_status, "blocked")
        self.assertIn("Odoo instance override payload", "; ".join(plan.blockers))
        for value in override_values.values():
            self.assertNotIn(value, plan.model_dump_json())
        self.assertEqual(store.deployment_records, [])

    def test_plan_names_secret_settings_whose_references_disagree_with_lane_delivery(
        self,
    ) -> None:
        # CM testing's shape: the override names the context binding, while the
        # lane delivers its own exact binding for the same env key.
        env_key = "ODOO_OVERRIDE_SECRET__CONFIG_PARAM__CM_DATA__DB__PASSWORD"
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            odoo_instance_override_record=OdooInstanceOverrideRecord(
                context="cm",
                instance="testing",
                config_parameters=(
                    OdooConfigParameterOverride(
                        key="cm_data.db.password",
                        value=OdooOverrideValue(
                            source="secret_binding", secret_binding_id="context-password"
                        ),
                    ),
                ),
                updated_at="2026-10-16T12:00:00Z",
            ),
        )
        store.secret_records = tuple(
            SecretRecord(
                secret_id=name,
                scope="context_instance" if instance else "context",
                integration="runtime_environment",
                name=name,
                context="cm",
                instance=instance,
                current_version_id=f"{name}-version",
                created_at="2026-10-16T12:00:00Z",
                updated_at="2026-10-16T12:00:00Z",
            )
            for instance, name in (("", "context-password"), ("testing", "lane-password"))
        )
        store.secret_bindings = tuple(
            SecretBinding(
                binding_id=record.secret_id,
                secret_id=record.secret_id,
                integration="runtime_environment",
                binding_key=env_key,
                context="cm",
                instance=record.instance,
                created_at="2026-10-16T12:00:00Z",
                updated_at="2026-10-16T12:00:00Z",
            )
            for record in store.secret_records
        )
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
        ):
            plan = build_odoo_stable_target_replacement_plan(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementRequest(
                    product=store.profile.product, instance="testing"
                ),
                dokploy_request=_request,
            )
        self.assertEqual(plan.blocker_codes, ("config_parameter_secret_reference_disagrees",))
        self.assertEqual(
            plan.blocker_keys, {"config_parameter_secret_reference_disagrees": (env_key,)}
        )
        for binding_id in ("context-password", "lane-password"):
            self.assertNotIn(binding_id, plan.model_dump_json())
        self.assertEqual(store.deployment_records, [])

    def test_apply_rechecks_provider_only_keys_after_ready_plan_before_provider_write(
        self,
    ) -> None:
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
        )
        initial_env = "\n".join(
            (
                *_DATABASE_ENV_LINES,
                "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                "ODOO_DB_VOLUME=cm_testing_odoo_db",
            )
        )
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                side_effect=[
                    {"name": "cm-testing", "env": initial_env},
                    {"name": "cm-testing", "env": initial_env + "\nODOO_WEB_HOST_PORT=18069"},
                ],
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment({}),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
            ) as sync_source,
        ):
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product=store.profile.product, instance="testing"
                ),
                dokploy_request=_request,
            )
        self.assertEqual(result.deploy_status, "fail")
        self.assertIn("1 provider-only env key(s)", result.error_message)
        self.assertEqual(result.error_code, "deploy_blocked.provider_only_keys")
        self.assertEqual(result.error_detail_keys, ("ODOO_WEB_HOST_PORT",))
        failure = store.deployment_records[-1].failure
        assert failure is not None
        self.assertEqual(failure.code, "deploy_blocked.provider_only_keys")
        self.assertEqual(failure.keys, ("ODOO_WEB_HOST_PORT",))
        self.assertEqual(
            failure.description,
            deploy_failure_description("deploy_blocked.provider_only_keys"),
        )
        sync_source.assert_not_called()

    def test_apply_keeps_a_new_database_password_off_retained_testing_data(self) -> None:
        # 2026-10-17: OPW testing's local passwords were regenerated while its
        # database volume, created with the old password, stayed in place.
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
        )
        live_env = "\n".join(
            (
                *_DATABASE_ENV_LINES,
                "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                "ODOO_DB_VOLUME=cm_testing_odoo_db",
            )
        )
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={"name": "cm-testing", "env": live_env},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment({"ODOO_DB_PASSWORD": "generated-local-password"}),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
            ) as sync_source,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env"
            ) as update_env,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ) as trigger_deploy,
        ):
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product=store.profile.product, instance="testing"
                ),
                dokploy_request=_request,
            )

        self.assertEqual(result.deploy_status, "fail")
        self.assertEqual(result.error_code, "deploy_blocked.retained_database_credential_changed")
        self.assertEqual(result.error_detail_keys, ("ODOO_DB_PASSWORD",))
        failure = store.deployment_records[-1].failure
        assert failure is not None
        self.assertEqual(failure.code, result.error_code)
        self.assertEqual(failure.description, deploy_failure_description(result.error_code))
        for text in (result.model_dump_json(), store.deployment_records[-1].model_dump_json()):
            self.assertNotIn("generated-local-password", text)
            self.assertNotIn("test_password", text)
        sync_source.assert_not_called()
        update_env.assert_not_called()
        trigger_deploy.assert_not_called()

    def test_apply_refuses_platform_credential_before_provider_write(self) -> None:
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
        )
        initial_env = "\n".join(
            (
                *_DATABASE_ENV_LINES,
                "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                "ODOO_DB_VOLUME=cm_testing_odoo_db",
            )
        )
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={"name": "cm-testing", "env": initial_env},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                side_effect=runtime_platform_credentials.PlatformCredentialRefusedError(
                    target="cm/testing",
                    findings=(
                        runtime_platform_credentials.PlatformCredentialFinding(
                            key="DOKPLOY_TOKEN",
                            reason="platform_credential_key",
                            source="lane record",
                        ),
                    ),
                ),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
            ) as sync_source,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env"
            ) as update_env,
        ):
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product=store.profile.product, instance="testing"
                ),
                dokploy_request=_request,
            )
        self.assertEqual(result.deploy_status, "fail")
        self.assertIn("DOKPLOY_TOKEN", result.error_message)
        self.assertNotIn("record-deploy-token", result.error_message)
        self.assertEqual(result.error_code, "deploy_blocked.platform_credential_refused")
        self.assertEqual(result.error_detail_keys, ("DOKPLOY_TOKEN",))
        failure = store.deployment_records[-1].failure
        assert failure is not None
        self.assertNotIn("record-deploy-token", failure.model_dump_json())
        sync_source.assert_not_called()
        update_env.assert_not_called()

    def test_build_plan_blocks_upstream_restore_without_issue_backed_policy(self) -> None:
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "opw-prod",
                    "sourceType": "raw",
                    "composePath": "docker-compose.yml",
                    "composeFile": "services: {}",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-opw", "status": "success"},
            ),
        ):
            plan = build_odoo_stable_target_replacement_plan(
                control_plane_root=Path("."),
                record_store=_Store(
                    profile=_opw_profile_with_prelaunch_policy(enabled=False),
                    target_record=_opw_target_record(),
                    target_id_record=_opw_target_id_record(),
                ),
                request=OdooStableTargetReplacementRequest(
                    product="odoo-tenant-opw",
                    instance="prod",
                    allow_empty_data=True,
                    data_source_mode="upstream_restore",
                    confirmation="restore opw upstream",
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(plan.plan_status, "blocked")
        self.assertIn("prelaunch rebuild is not enabled", "; ".join(plan.blockers))

    def test_build_plan_blocks_upstream_restore_disallowed_by_lane_data_policy(self) -> None:
        profile = _opw_profile_with_prelaunch_policy(enabled=True)
        lane = profile.lanes[0].model_copy(update={"odoo_data_policy": ProductOdooLaneDataPolicy()})
        profile = profile.model_copy(update={"lanes": (lane,)})
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "opw-prod",
                    "sourceType": "raw",
                    "composePath": "docker-compose.yml",
                    "composeFile": "services: {}",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-opw", "status": "success"},
            ),
        ):
            plan = build_odoo_stable_target_replacement_plan(
                control_plane_root=Path("."),
                record_store=_Store(
                    profile=profile,
                    target_record=_opw_target_record(),
                    target_id_record=_opw_target_id_record(),
                ),
                request=OdooStableTargetReplacementRequest(
                    product="odoo-tenant-opw",
                    instance="prod",
                    allow_empty_data=True,
                    data_source_mode="upstream_restore",
                    confirmation="restore opw upstream",
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(plan.plan_status, "blocked")
        self.assertIn("lane data policy", "; ".join(plan.blockers))
        self.assertIn("'upstream_restore'", "; ".join(plan.blockers))

    def test_override_environment_names_follow_both_payload_lists_and_reject_unknowns(self) -> None:
        context, instance = "sample", "testing"
        raw: dict[str, Any] = {
            "context": context,
            "instance": instance,
            "config_parameters": [
                {
                    "key": "sample.setting",
                    "value": {
                        "source": "secret_binding",
                        "secret_binding_id": "config-binding",
                        "environment_variable": "CONFIG_INPUT",
                    },
                }
            ],
            "addon_settings": [
                {
                    "addon": "sample",
                    "setting": "option",
                    "value": {
                        "source": "secret_binding",
                        "secret_binding_id": "addon-binding",
                        "environment_variable": "ADDON_INPUT",
                    },
                },
                {
                    "addon": "sample",
                    "setting": "text",
                    "value": {
                        "source": "literal",
                        "value": "PRIVATE_LITERAL",
                    },
                },
            ],
        }
        payload = OdooPostDeployPayload.model_validate(raw)

        def encoded(value: dict[str, Any]) -> dict[str, str]:
            return {
                ODOO_INSTANCE_OVERRIDES_PAYLOAD_ENV_KEY: base64.b64encode(
                    json.dumps(value).encode()
                ).decode("ascii")
            }

        self.assertEqual(
            _override_environment_keys(encoded(raw), context=context, instance=instance),
            payload.required_container_environment_keys,
        )
        self.assertEqual(
            _override_environment_keys(
                encoded({"context": context, "instance": instance}),
                context=context,
                instance=instance,
            ),
            (),
        )
        for changed in (
            {**raw, "context": "another"},
            {**raw, "schema_version": payload.schema_version + 1},
            {**raw, "config_parameters": "PRIVATE_INVALID"},
            {
                **raw,
                "addon_settings": [
                    {
                        "addon": "sample",
                        "setting": "text",
                        "value": {
                            "source": "literal",
                            "value": "x" * ODOO_OVERRIDE_READ_MAX_BYTES,
                        },
                    }
                ],
            },
            {
                **raw,
                "config_parameters": [
                    {
                        "key": f"sample.setting{index}",
                        "value": {
                            "source": "secret_binding",
                            "secret_binding_id": f"binding-{index}",
                            "environment_variable": f"INPUT_{index}",
                        },
                    }
                    for index in range(ODOO_OVERRIDE_READ_MAX_KEYS + 1)
                ],
            },
        ):
            with self.subTest(changed=list(changed)):
                self.assertIsNone(
                    _override_environment_keys(encoded(changed), context=context, instance=instance)
                )
        for environment in ({}, {ODOO_INSTANCE_OVERRIDES_PAYLOAD_ENV_KEY: "not-base64"}):
            self.assertIsNone(
                _override_environment_keys(environment, context=context, instance=instance)
            )
        raw["config_parameters"][0]["value"]["environment_variable"] = "not=an=environment=name"
        self.assertIsNone(
            _override_environment_keys(encoded(raw), context=context, instance=instance)
        )

    def test_build_plan_reports_ready_when_records_and_volume_contract_exist(self) -> None:
        from tests.test_odoo_testing_restore import generation

        manifest = _artifact_manifest()
        target = _target_record()
        rendered_compose = control_plane_dokploy.render_odoo_raw_compose_file(
            image_reference=f"{manifest.image.repository}@{manifest.image.digest}",
            hold_web_until_integration_readback=web_held_until_integration_readback(
                target.instance
            ),
            domain_hosts=target.domains,
            runtime_port=_profile().runtime_port,
        )
        changed_compose = yaml.safe_load(rendered_compose)
        changed_compose["services"]["web"]["command"] = ["different-startup"]
        overrides = OdooPostDeployPayload.model_validate(
            {
                "context": target.context,
                "instance": target.instance,
                "config_parameters": [
                    {
                        "key": "sample.user",
                        "value": {
                            "source": "secret_binding",
                            "secret_binding_id": "sample-binding",
                            "environment_variable": next(iter(_DATABASE_ENV)),
                        },
                    }
                ],
            }
        )
        encoded_overrides = base64.b64encode(overrides.to_wire_json_bytes()).decode("ascii")
        fresh = generation().model_copy(
            update={
                "product": _profile().product,
                "context": target.context,
                "completed_at": generation().prepared_at,
            }
        )
        isolated_compose = _render_replacement_compose(
            image_reference=f"{manifest.image.repository}@{manifest.image.digest}",
            instance=target.instance,
            domain_hosts=target.domains,
            runtime_port=_profile().runtime_port,
            published_copy=None,
            generation=fresh,
        )
        cases: tuple[dict[str, Any], ...] = (
            {"name": "matching"},
            {
                "name": "pending lock capacity change",
                "settings": {"POSTGRES_MAX_LOCKS_PER_TRANSACTION": "1024"},
                "match": False,
            },
            {
                "name": "completed isolated generation",
                "generation": fresh,
                "compose": isolated_compose,
            },
            {"name": "isolated generation plain source", "generation": fresh, "match": False},
            {
                "name": "pending generation",
                "generation": fresh.model_copy(update={"completed_at": ""}),
                "compose": isolated_compose,
                "match": None,
                "status": "blocked",
            },
            {"name": "advisory render failure", "render_error": True, "match": None},
            {"name": "JSON", "compose": json.dumps(yaml.safe_load(rendered_compose))},
            {"name": "different startup", "compose": json.dumps(changed_compose), "match": False},
            {"name": "empty document", "compose": "", "match": None},
            {"name": "malformed document", "compose": "services: [", "match": None},
            {"name": "empty services", "compose": "services: {}", "match": None},
            {"name": "other source", "provider": {"sourceType": "git"}, "match": None},
            {"name": "missing source", "provider": {"sourceType": ""}, "match": None},
            {"name": "other path", "provider": {"composePath": "other.yml"}, "match": None},
            {"name": "missing path", "provider": {"composePath": ""}, "match": None},
            {"name": "foreign product", "identity": {"product": "another"}, "match": None},
            {"name": "foreign context", "identity": {"context": "another"}, "match": None},
            {"name": "foreign instance", "identity": {"instance": "prod"}, "match": None},
            {"name": "foreign artifact", "identity": {"artifact_id": "another"}, "match": None},
            {"name": "foreign revision", "identity": {"source_git_ref": "another"}, "match": None},
            {"name": "incomplete identity", "identity": {"source_git_ref": ""}, "match": None},
            {
                "name": "future artifact",
                "manifest": _artifact_manifest(artifact_id="candidate"),
                "request": {"artifact_id": "candidate", "source_git_ref": manifest.source_commit},
                "match": None,
            },
            {
                "name": "inventory revision",
                "inventory": _inventory().model_copy(update={"source_git_ref": "another"}),
                "request": {
                    "artifact_id": manifest.artifact_id,
                    "source_git_ref": manifest.source_commit,
                },
                "match": None,
            },
            {
                "name": "manifest revision",
                "manifest": _artifact_manifest(source_commit="another"),
                "match": None,
                "status": "blocked",
            },
            {
                "name": "manifest repository",
                "manifest": _artifact_manifest(image_repository="ghcr.io/cbusillo/another"),
                "match": None,
                "status": "blocked",
            },
            {
                "name": "render failure",
                "domains": ("invalid`host",),
                "match": None,
                "status": "blocked",
            },
            {
                "name": "generation failure",
                "generation_error": ValueError("unavailable"),
                "match": None,
                "status": "blocked",
            },
        )
        for case in cases:
            with self.subTest(case=case["name"]):
                identity = RuntimeIdentity(
                    product=_profile().product,
                    context=target.context,
                    instance=target.instance,
                    source_git_ref=manifest.source_commit,
                    deployment_record_id="deployment-cm-testing",
                    artifact_id=manifest.artifact_id,
                ).model_dump(mode="json")
                identity.update(case.get("identity", {}))
                provider = {
                    "name": "cm-testing",
                    "sourceType": "raw",
                    "composePath": "docker-compose.yml",
                    "composeFile": case.get("compose", rendered_compose),
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                            f"LAUNCHPLANE_RUNTIME_IDENTITY_JSON={json.dumps(identity)}",
                            f"{ODOO_INSTANCE_OVERRIDES_PAYLOAD_ENV_KEY}={encoded_overrides}",
                        )
                    ),
                    **case.get("provider", {}),
                }
                domains = case.get("domains", target.domains)

                render_attempts = 0

                def render(**kwargs: Any) -> str:
                    nonlocal render_attempts
                    render_attempts += 1
                    if case.get("render_error") and render_attempts == 2:
                        raise click.ClickException("advisory render refused")
                    return _render_replacement_compose(**kwargs)

                with (
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement._render_replacement_compose",
                        side_effect=render,
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement._domains_for_target",
                        return_value=domains,
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.read_current_testing_generation",
                        return_value=case.get("generation"),
                        side_effect=case.get("generation_error"),
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                        return_value=("host", "token"),
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                        return_value=provider,
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                        return_value={"deploymentId": "deploy-123", "status": "success"},
                    ),
                ):
                    plan = build_odoo_stable_target_replacement_plan(
                        control_plane_root=Path("."),
                        record_store=_Store(
                            target_record=target,
                            target_id_record=_target_id_record(),
                            inventory=case.get("inventory", _inventory()),
                            artifact_manifest=case.get("manifest", manifest),
                            runtime_environment_records=tuple(
                                record.model_copy(
                                    update={"env": {**record.env, **case.get("settings", {})}}
                                )
                                if record.scope == "instance"
                                else record
                                for record in _runtime_environment_records_for_profile(_profile())
                            ),
                        ),
                        request=OdooStableTargetReplacementRequest(
                            product=_profile().product,
                            instance=target.instance,
                            **case.get("request", {}),
                        ),
                        dokploy_request=cast(DokployRequest, _request),
                    )
                self.assertEqual(plan.plan_status, case.get("status", "ready"))
                self.assertEqual(plan.context, target.context)
                assert plan.current_target is not None
                self.assertEqual(plan.current_target.required_volume_keys_missing, ())
                self.assertEqual(
                    plan.current_target.live_volume_values,
                    {
                        "ODOO_DATA_VOLUME": "cm_testing_odoo_data",
                        "ODOO_LOG_VOLUME": "cm_testing_odoo_logs",
                        "ODOO_DB_VOLUME": "cm_testing_odoo_db",
                    },
                )
                self.assertTrue(plan.current_target.runtime_identity_present)
                self.assertEqual(plan.current_target.domain_hosts, domains)
                self.assertIs(
                    plan.current_target.compose_matches_generated, case.get("match", True)
                )
                self.assertEqual(
                    plan.current_target.override_environment_keys,
                    overrides.required_container_environment_keys,
                )

    def test_build_plan_blocks_when_selected_artifact_omits_required_modules(self) -> None:
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
        ):
            plan = build_odoo_stable_target_replacement_plan(
                control_plane_root=Path("."),
                record_store=_Store(
                    target_record=_target_record(),
                    target_id_record=_target_id_record(),
                    inventory=_inventory(),
                    artifact_manifest=_artifact_manifest(odoo_install_modules=("cm_website",)),
                ),
                request=OdooStableTargetReplacementRequest(
                    product="odoo-tenant-cm", instance="testing"
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(plan.plan_status, "blocked")
        blockers = "; ".join(plan.blockers)
        self.assertIn("launchplane_settings", blockers)
        self.assertIn("disable_odoo_online", blockers)

    def test_build_plan_accepts_explicit_artifact_override(self) -> None:
        selected_manifest = _artifact_manifest(
            artifact_id="artifact-cm-selected",
            source_commit="feed123",
        )
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
        ):
            plan = build_odoo_stable_target_replacement_plan(
                control_plane_root=Path("."),
                record_store=_Store(
                    target_record=_target_record(),
                    target_id_record=_target_id_record(),
                    inventory=_inventory(),
                    artifact_manifests=(_artifact_manifest(), selected_manifest),
                ),
                request=OdooStableTargetReplacementRequest(
                    product="odoo-tenant-cm",
                    instance="testing",
                    artifact_id=selected_manifest.artifact_id,
                    source_git_ref=selected_manifest.source_commit,
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(plan.plan_status, "ready")
        self.assertEqual(plan.expected_artifact_id, selected_manifest.artifact_id)
        self.assertEqual(plan.expected_source_git_ref, selected_manifest.source_commit)

    def test_build_plan_blocks_explicit_artifact_from_foreign_repository(self) -> None:
        selected_manifest = _artifact_manifest(
            artifact_id="artifact-cm-foreign",
            source_commit="feed123",
            image_repository="ghcr.io/cbusillo/other-product",
        )
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
        ):
            plan = build_odoo_stable_target_replacement_plan(
                control_plane_root=Path("."),
                record_store=_Store(
                    target_record=_target_record(),
                    target_id_record=_target_id_record(),
                    inventory=_inventory(),
                    artifact_manifests=(_artifact_manifest(), selected_manifest),
                ),
                request=OdooStableTargetReplacementRequest(
                    product="odoo-tenant-cm",
                    instance="testing",
                    artifact_id=selected_manifest.artifact_id,
                    source_git_ref=selected_manifest.source_commit,
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(plan.plan_status, "blocked")
        self.assertIn(
            "Selected artifact image repository does not match product profile.",
            plan.blockers,
        )

    def test_build_plan_blocks_when_current_artifact_changed_after_preflight(self) -> None:
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
        ):
            plan = build_odoo_stable_target_replacement_plan(
                control_plane_root=Path("."),
                record_store=_Store(
                    target_record=_target_record(),
                    target_id_record=_target_id_record(),
                    inventory=_inventory(),
                ),
                request=OdooStableTargetReplacementRequest(
                    product="odoo-tenant-cm",
                    instance="testing",
                    expected_current_artifact_id="artifact-cm-before-read",
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(plan.plan_status, "blocked")
        self.assertIn(
            "Current inventory artifact changed after operational readiness preflight.",
            plan.blockers,
        )

    def test_build_plan_blocks_without_target_records(self) -> None:
        plan = build_odoo_stable_target_replacement_plan(
            control_plane_root=Path("."),
            record_store=_Store(),
            request=OdooStableTargetReplacementRequest(
                product="odoo-tenant-cm", instance="testing"
            ),
        )

        self.assertEqual(plan.plan_status, "blocked")
        self.assertIn("Launchplane has no Dokploy target record for this lane.", plan.blockers)
        self.assertIn("Launchplane has no Dokploy target-id record for this lane.", plan.blockers)
        self.assertEqual(len(plan.blocker_codes), len(plan.blockers))
        self.assertEqual(
            plan.blocker_codes[:2], ("target_record_missing", "target_id_record_missing")
        )

    def test_build_plan_reports_missing_product_profile_as_operator_error(self) -> None:
        with self.assertRaises(click.ClickException) as raised_error:
            build_odoo_stable_target_replacement_plan(
                control_plane_root=Path("."),
                record_store=_Store(),
                request=OdooStableTargetReplacementRequest(
                    product="missing-tenant", instance="testing"
                ),
            )

        self.assertIn(
            "Launchplane has no product profile record for 'missing-tenant'.",
            str(raised_error.exception),
        )

    def test_build_plan_blocks_missing_volume_contract(self) -> None:
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={"name": "cm-testing", "env": "ODOO_DATA_VOLUME=data"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value=None,
            ),
        ):
            plan = build_odoo_stable_target_replacement_plan(
                control_plane_root=Path("."),
                record_store=_Store(
                    target_record=_target_record(),
                    target_id_record=_target_id_record(),
                ),
                request=OdooStableTargetReplacementRequest(
                    product="odoo-tenant-cm", instance="testing", allow_empty_data=True
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(plan.plan_status, "blocked")
        self.assertIn("ODOO_LOG_VOLUME", plan.blockers[0])
        self.assertIn("ODOO_DB_VOLUME", plan.blockers[0])
        self.assertIn(
            "Current target does not expose a Launchplane runtime identity yet.", plan.warnings
        )

    def test_build_plan_blocks_existing_data_when_desired_volume_authority_drifted(
        self,
    ) -> None:
        runtime_records = _runtime_environment_records_for_profile(_profile())
        drifted_record = runtime_records[0].model_copy(
            update={
                "env": {
                    **runtime_records[0].env,
                    "ODOO_DATA_VOLUME": "cm_testing_replacement_data",
                }
            }
        )
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
        ):
            plan = build_odoo_stable_target_replacement_plan(
                control_plane_root=Path("."),
                record_store=_Store(
                    target_record=_target_record(),
                    target_id_record=_target_id_record(),
                    inventory=_inventory(),
                    runtime_environment_records=(drifted_record,),
                ),
                request=OdooStableTargetReplacementRequest(
                    product="odoo-tenant-cm",
                    instance="testing",
                    data_source_mode="existing",
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(plan.plan_status, "blocked")
        blocker = "; ".join(plan.blockers)
        self.assertIn("DB-backed desired authority", blocker)
        self.assertIn("ODOO_DATA_VOLUME", blocker)
        self.assertNotIn("cm_testing_odoo_data", blocker)
        self.assertNotIn("cm_testing_replacement_data", blocker)
        self.assertIn("volume_authority_drift", plan.blocker_codes)
        self.assertIn("ODOO_DATA_VOLUME", plan.blocker_keys["volume_authority_drift"])
        self.assertEqual(
            next(step for step in plan.steps if step.step_id == "volume-contract").status,
            "blocked",
        )

    def test_build_plan_rejects_non_odoo_profile(self) -> None:
        with self.assertRaises(click.ClickException):
            build_odoo_stable_target_replacement_plan(
                control_plane_root=Path("."),
                record_store=_Store(profile=_profile(driver_id="generic-web")),
                request=OdooStableTargetReplacementRequest(
                    product="odoo-tenant-cm", instance="testing"
                ),
            )

    def test_target_health_url_uses_odoo_runtime_identity_path(self) -> None:
        profile = _profile().model_copy(update={"health_path": "/cm-website/health"})
        lane = profile.lanes[0]

        health_url = _target_health_url(
            profile=profile,
            lane=lane,
            domains=("cm-website-testing.shinycomputers.com",),
        )

        self.assertEqual(
            health_url,
            "https://cm-website-testing.shinycomputers.com/launchplane/health",
        )

    def test_target_health_url_ignores_stale_derived_product_health_url(self) -> None:
        profile = _profile().model_copy(update={"health_path": "/cm-website/health"})
        lane = profile.lanes[0].model_copy(
            update={
                "base_url": "https://cm-website-testing.shinycomputers.com/",
                "health_url": "HTTPS://CM-WEBSITE-TESTING.SHINYCOMPUTERS.COM/cm-website/health/",
            }
        )

        health_url = _target_health_url(
            profile=profile,
            lane=lane,
            domains=("cm-website-testing.shinycomputers.com",),
        )

        self.assertEqual(
            health_url,
            "https://cm-website-testing.shinycomputers.com/launchplane/health",
        )

    def test_target_health_url_allows_explicit_lane_override(self) -> None:
        profile = _profile().model_copy(update={"health_path": "/cm-website/health"})
        lane = profile.lanes[0].model_copy(
            update={"health_url": "https://internal.example.test/web/health"}
        )

        health_url = _target_health_url(
            profile=profile,
            lane=lane,
            domains=("cm-website-testing.shinycomputers.com",),
        )

        self.assertEqual(health_url, "https://internal.example.test/web/health")

    def test_apply_recreates_target_in_place_and_writes_breadcrumb_inventory(self) -> None:
        clock = [datetime.now(timezone.utc)]
        durations = {
            phase: timedelta(seconds=seconds)
            for phase, seconds in (
                ("provider_deploy", 3),
                ("post_deploy", 5),
                ("readiness", 7),
                ("runtime_identity", 11),
            )
        }
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
            artifact_manifest=_artifact_manifest(
                odoo_install_modules=(
                    "launchplane_settings",
                    "disable_odoo_online",
                    "cm_website",
                )
            ),
            odoo_instance_override_record=OdooInstanceOverrideRecord(
                context="cm",
                instance="testing",
                website_bootstrap=OdooWebsiteBootstrapPayload(
                    tenant="cm",
                    name="Cell Mechanic",
                    canonical_url="https://cm-website-local.shinycomputers.com",
                    homepage_url="/cell-mechanic",
                    primary_page_xmlid="cm_website.website_page_cell_mechanic",
                    logo_path="addons/cm_website/static/src/img/cell_mechanic_logo_hi_res_v2.png",
                    logo_alt="Cell Mechanic",
                ),
                updated_at="2026-06-13T18:00:00Z",
            ),
        )
        store.runtime_environment_records = tuple(
            record.model_copy(
                update={"schema_version": 2, "retired_provider_keys": ("LEGACY_PASSWORD",)}
            )
            if record.scope == "instance"
            else record
            for record in store.runtime_environment_records
        )
        persisted_env = ""
        persisted_compose_file = "services: {}"
        domain_records: list[JsonValue] = []
        deployment_records: list[JsonValue] = [{"deploymentId": "deploy-123", "status": "success"}]
        stale_payload_b64 = base64.b64encode(b'{"stale":true}').decode("ascii")
        route_name = control_plane_dokploy._traefik_route_name(
            domain_host="cm-testing.shinycomputers.com"
        )

        def _fetch_target_payload(**_: object) -> JsonValue:
            return cast(
                JsonObject,
                {
                    "name": "cm-testing",
                    "appName": "cm-testing",
                    "composeStatus": "done",
                    "composeType": "docker-compose",
                    "sourceType": "raw",
                    "serverId": "server-1",
                    "composePath": "docker-compose.yml",
                    "composeFile": persisted_compose_file,
                    "deployments": deployment_records,
                    "env": persisted_env
                    or "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "LEGACY_PASSWORD=old-provider-secret",
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                            "ODOO_ADDONS_PATH=/opt/project/addons,/opt/launchplane/addons,/odoo/addons",
                            "ODOO_INSTALL_MODULES=stale_module,disable_odoo_online",
                            f"{ODOO_INSTANCE_OVERRIDES_PAYLOAD_ENV_KEY}={stale_payload_b64}",
                            f"{LAUNCHPLANE_INSTANCE_OVERRIDES_REQUIRED_ENV_KEY}=true",
                        )
                    ),
                },
            )

        def _dokploy_request(path: str, query: object | None = None, **kwargs: object) -> JsonValue:
            if path == "/api/domain.byComposeId" and domain_records:
                return domain_records
            if path == "/api/docker.getContainersByAppNameMatch":
                self.assertEqual(
                    query,
                    {
                        "appName": "cm-testing",
                        "appType": "docker-compose",
                        "serverId": "server-1",
                    },
                )
                return [
                    {
                        "containerId": "container-web",
                        "name": "cm-testing-web-1",
                        "state": "running",
                        "status": "Up 1 minute",
                    },
                    {"containerId": "container-db", "name": "cm-testing-db-1"},
                ]
            if path == "/api/docker.getConfig":
                self.assertEqual(
                    query,
                    {"containerId": "container-web", "serverId": "server-1"},
                )
                return {
                    "Config": {
                        "Labels": {
                            "traefik.enable": "true",
                            "traefik.docker.network": "dokploy-network",
                            f"traefik.http.routers.{route_name}-web.rule": "Host(`cm-testing.shinycomputers.com`)",
                            f"traefik.http.routers.{route_name}-websecure.rule": "Host(`cm-testing.shinycomputers.com`)",
                        }
                    },
                    "NetworkSettings": {
                        "Networks": {"cm-testing_default": {}, "dokploy-network": {}}
                    },
                }
            return _request(path=path, query=query, **kwargs)

        def _ensure_domain(**_: object) -> str:
            domain_records[:] = [
                {
                    "domainId": "domain-cm-testing",
                    "host": "cm-testing.shinycomputers.com",
                    "serviceName": "web",
                    "port": 8069,
                    "https": True,
                    "certificateType": "none",
                    "domainType": "compose",
                    "path": "/",
                    "internalPath": "/",
                    "stripPath": False,
                    "uniqueConfigKey": 42,
                }
            ]
            return "domain-cm-testing"

        def _update_env(*, env_text: str, **_: object) -> None:
            nonlocal persisted_env
            persisted_env = env_text

        def _wait_for_deploy(**_: object) -> None:
            clock[0] += durations["provider_deploy"]
            deployment_records.insert(0, {"deploymentId": "deploy-456", "status": "done"})

        post_deploy_result = OdooPostDeployResult(
            context="cm",
            instance="testing",
            phase="deploy",
            post_deploy_status="pass",
            override_status="pass",
            override_record_found=True,
            override_payload_rendered=True,
            override_count=2,
            website_bootstrap_included=True,
            override_evidence={
                "config_parameter_count": "1",
                "post_deploy_readback_log_available": "true",
                "post_deploy_readback_website_bootstrap_domain_matches_canonical": "true",
                "website_bootstrap_included": "true",
            },
        )
        rendered_compose_file = control_plane_dokploy.render_odoo_raw_compose_file(
            hold_web_until_integration_readback=False,
            image_reference="ghcr.io/cbusillo/odoo-tenant-cm@sha256:artifact",
            domain_hosts=("cm-testing.shinycomputers.com",),
            runtime_port=8069,
            include_max_locks_per_transaction=True,
        )

        def _sync_source(*, compose_file: str, **_: object) -> dict[str, str]:
            nonlocal persisted_compose_file
            persisted_compose_file = compose_file
            return {
                "source_type": "raw",
                "compose_sha256": control_plane_dokploy.compose_file_sha256(compose_file),
                "changed": "true",
            }

        def timed_post_deploy(**_: object) -> OdooPostDeployResult:
            clock[0] += durations["post_deploy"]
            return post_deploy_result

        def timed_readiness(**_: object) -> OdooVerificationResult:
            clock[0] += durations["readiness"]
            return _verification_result()

        def timed_identity(**kwargs: Any) -> object:
            clock[0] += durations["runtime_identity"]
            return _matching_runtime_identity_healthcheck(**kwargs)

        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.utc_now_timestamp",
                side_effect=lambda: clock[0].isoformat(),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                side_effect=_fetch_target_payload,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(
                    {"ODOO_WORKERS": "2", "POSTGRES_MAX_LOCKS_PER_TRANSACTION": "1024"}
                ),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source",
                side_effect=_sync_source,
            ) as sync_source,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.render_odoo_raw_compose_file",
                wraps=control_plane_dokploy.render_odoo_raw_compose_file,
            ) as render_compose,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.ensure_compose_web_domain_route"
            ) as ensure_domain,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.fetch_dokploy_converted_compose_file",
                return_value=rendered_compose_file,
            ) as fetch_converted_compose,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env",
                side_effect=_update_env,
            ) as update_env,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ) as trigger_deploy,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.wait_for_target_deployment"
            ) as wait_deploy,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.execute_odoo_post_deploy",
                side_effect=timed_post_deploy,
            ) as post_deploy,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.verify_odoo_stable_readiness",
                side_effect=timed_readiness,
            ) as verify_readiness,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.wait_for_runtime_identity_healthcheck_with_retry",
                side_effect=timed_identity,
            ) as verify_runtime_identity,
        ):
            ensure_domain.side_effect = _ensure_domain
            wait_deploy.side_effect = _wait_for_deploy
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product="odoo-tenant-cm", instance="testing"
                ),
                dokploy_request=cast(DokployRequest, _dokploy_request),
            )

        self.assertEqual(result.deploy_status, "pass")
        self.assertEqual(result.post_deploy_status, "pass")
        self.assertEqual(result.post_deploy_override_status, "pass")
        self.assertTrue(result.post_deploy_override_record_found)
        self.assertTrue(result.post_deploy_override_payload_rendered)
        self.assertEqual(result.post_deploy_override_count, 2)
        self.assertTrue(result.post_deploy_website_bootstrap_included)
        self.assertEqual(result.post_deploy_override_evidence["config_parameter_count"], "1")
        self.assertEqual(
            result.post_deploy_override_evidence[
                "post_deploy_readback_website_bootstrap_domain_matches_canonical"
            ],
            "true",
        )
        self.assertEqual(result.health_status, "pass")
        self.assertEqual(result.canonical_status, "pass")
        self.assertEqual(result.logo_status, "pass")
        self.assertTrue(result.runtime_identity_injected)
        self.assertEqual(result.target_name, "cm-testing")
        self.assertEqual(
            result.image_reference,
            "ghcr.io/cbusillo/odoo-tenant-cm@sha256:artifact",
        )
        render_compose.assert_called_with(
            image_reference=result.image_reference,
            hold_web_until_integration_readback=True,
            domain_hosts=("cm-testing.shinycomputers.com",),
            runtime_port=8069,
            publish_host_ports=True,
            mount_workflow_ssh=True,
            isolated_testing=False,
            domain_certificate_type="none",
            workers=2,
            include_max_locks_per_transaction=True,
        )
        sync_source.assert_called_once()
        from control_plane.testing_activation_compose import interpolate

        database_command = yaml.safe_load(persisted_compose_file)["services"]["database"]["command"]
        environment = control_plane_dokploy.parse_dokploy_env_text(persisted_env)
        self.assertIn(
            "max_locks_per_transaction=1024",
            [interpolate(arg, environment) for arg in database_command],
        )
        self.assertEqual(sync_source.call_args.kwargs["compose_name"], "cm-testing")
        ensure_domain.assert_called_once_with(
            host="host",
            token="token",
            compose_id="compose-cm-testing",
            domain_host="cm-testing.shinycomputers.com",
            runtime_port=8069,
        )
        update_env.assert_called_once()
        self.assertEqual(fetch_converted_compose.call_count, 2)
        trigger_deploy.assert_called_once()
        wait_deploy.assert_called_once()
        post_deploy.assert_called_once()
        self.assertFalse(post_deploy.call_args.kwargs["run_destructive_restore"])
        assert store.odoo_instance_override_record is not None
        assert store.odoo_instance_override_record.website_bootstrap is not None
        self.assertEqual(
            store.odoo_instance_override_record.website_bootstrap.canonical_url,
            "https://cm-testing.shinycomputers.com",
        )
        verify_readiness.assert_called_once_with(
            base_url="https://cm-testing.shinycomputers.com",
            probe_base_url="",
            health_url="https://cm-testing.shinycomputers.com/launchplane/health",
            verify_health=True,
            verify_canonical=True,
            verify_logo=True,
            timeout_seconds=180,
            retry_interval_seconds=5,
        )
        self.assertEqual(
            result.health_url, "https://cm-testing.shinycomputers.com/launchplane/health"
        )
        self.assertEqual(result.canonical_url, "https://cm-testing.shinycomputers.com")
        self.assertEqual(
            result.logo_urls,
            ("https://cm-testing.shinycomputers.com/web/image/website/1/logo",),
        )
        self.assertEqual(result.verification_evidence.health_url, result.health_url)
        self.assertIn("LAUNCHPLANE_RUNTIME_IDENTITY_JSON=", persisted_env)
        self.assertIn("LAUNCHPLANE_DEPLOYMENT_RECORD_ID=", persisted_env)
        self.assertIn("LAUNCHPLANE_ARTIFACT_ID=artifact-cm-testing", persisted_env)
        self.assertIn("PLATFORM_CONTEXT=cm", persisted_env)
        self.assertIn("PLATFORM_INSTANCE=testing", persisted_env)
        self.assertNotIn("ODOO_WEB_COMMAND=/odoo/odoo-bin", persisted_env)
        self.assertIn("ODOO_WORKERS=2", persisted_env)
        persisted_env_map = control_plane_dokploy.parse_dokploy_env_text(persisted_env)
        self.assertEqual(
            persisted_env_map["ODOO_INSTALL_MODULES"],
            "launchplane_settings,disable_odoo_online,cm_website",
        )
        self.assertEqual(
            persisted_env_map["ODOO_ADDONS_PATH"],
            "/opt/project/addons,/opt/launchplane/addons,/odoo/addons,/opt/enterprise",
        )
        self.assertEqual(persisted_env_map[LAUNCHPLANE_WEBSITE_BOOTSTRAP_REQUIRED_ENV_KEY], "true")
        # A non-production lane carries an explicit Shopify clear even without settings.
        self.assertEqual(persisted_env_map[LAUNCHPLANE_INSTANCE_OVERRIDES_REQUIRED_ENV_KEY], "true")
        persisted_override_payload = json.loads(
            base64.b64decode(persisted_env_map[ODOO_INSTANCE_OVERRIDES_PAYLOAD_ENV_KEY]).decode(
                "utf-8"
            )
        )
        self.assertEqual(
            persisted_override_payload["website_bootstrap"]["canonical_url"],
            "https://cm-testing.shinycomputers.com",
        )
        self.assertEqual(
            persisted_override_payload["website_bootstrap"]["homepage_url"],
            "/cell-mechanic",
        )
        self.assertGreaterEqual(len(store.deployment_records), 2)
        final_deployment = store.deployment_records[-1]
        for phase, duration in durations.items():
            started = datetime.fromisoformat(final_deployment.runtime_source[f"{phase}_started_at"])
            finished = datetime.fromisoformat(
                final_deployment.runtime_source[f"{phase}_finished_at"]
            )
            self.assertEqual(finished - started, duration, phase)
        self.assertEqual(datetime.fromisoformat(final_deployment.deploy.finished_at), clock[0])
        self.assertEqual(final_deployment.deploy.status, "pass")
        self.assertEqual(
            final_deployment.post_deploy_update.evidence,
            post_deploy_result.override_evidence,
        )
        self.assertEqual(
            final_deployment.post_deploy_update.evidence["post_deploy_readback_log_available"],
            "true",
        )
        self.assertEqual(
            final_deployment.runtime_source["rendered_traefik_router_label_count"], "16"
        )
        self.assertEqual(
            final_deployment.runtime_source[
                "live_domain_cm-testing.shinycomputers.com_https_rule_present"
            ],
            "true",
        )
        self.assertEqual(
            final_deployment.runtime_source[
                "domain_route_domain_cm-testing.shinycomputers.com_record_present"
            ],
            "true",
        )
        self.assertEqual(
            final_deployment.runtime_source[
                "domain_route_domain_cm-testing.shinycomputers.com_service_name"
            ],
            "web",
        )
        self.assertEqual(
            final_deployment.runtime_source[
                "domain_route_domain_cm-testing.shinycomputers.com_port_matches_runtime"
            ],
            "true",
        )
        self.assertEqual(
            final_deployment.runtime_source["pre_deploy_compose_app_name"], "cm-testing"
        )
        self.assertEqual(
            final_deployment.runtime_source["post_deploy_latest_deployment_key"],
            "deploy-456",
        )
        self.assertEqual(
            final_deployment.runtime_source["converted_traefik_router_label_count"], "16"
        )
        self.assertEqual(
            final_deployment.runtime_source[
                "post_deploy_converted_domain_cm-testing.shinycomputers.com_https_rule_present"
            ],
            "true",
        )
        self.assertEqual(final_deployment.runtime_source["post_deploy_container_web_found"], "true")
        self.assertEqual(
            final_deployment.runtime_source["post_deploy_container_server_id_present"],
            "true",
        )
        self.assertEqual(
            final_deployment.runtime_source["post_deploy_container_traefik_enable"], "true"
        )
        self.assertEqual(
            final_deployment.runtime_source["post_deploy_container_traefik_network"],
            "dokploy-network",
        )
        self.assertEqual(
            final_deployment.runtime_source[
                "post_deploy_container_domain_cm-testing.shinycomputers.com_https_rule_present"
            ],
            "true",
        )
        self.assertEqual(
            final_deployment.runtime_source["post_deploy_container_has_dokploy_network"],
            "true",
        )
        self.assertEqual(
            final_deployment.runtime_source["runtime_override_payload_rendered"], "true"
        )
        self.assertEqual(
            final_deployment.runtime_source["runtime_override_website_bootstrap_required"],
            "true",
        )
        self.assertEqual(
            final_deployment.runtime_source["runtime_override_instance_required"], "true"
        )
        self.assertEqual(
            final_deployment.runtime_source["required_odoo_modules"],
            "launchplane_settings,disable_odoo_online",
        )
        self.assertEqual(
            final_deployment.runtime_source["artifact_odoo_install_modules"],
            "launchplane_settings,disable_odoo_online,cm_website",
        )
        self.assertEqual(
            final_deployment.runtime_source["odoo_install_modules"],
            "launchplane_settings,disable_odoo_online,cm_website",
        )
        self.assertNotIn("LEGACY_PASSWORD", persisted_env)
        self.assertEqual(final_deployment.runtime_source["retired_provider_key_count"], "1")
        self.assertEqual(
            final_deployment.runtime_source["retired_provider_keys"], "LEGACY_PASSWORD"
        )
        self.assertNotIn("old-provider-secret", json.dumps(result.model_dump(mode="json")))
        self.assertEqual(result.runtime_source, final_deployment.runtime_source)
        assert final_deployment.runtime_identity is not None
        self.assertEqual(final_deployment.runtime_identity.product, "odoo-tenant-cm")
        self.assertEqual(
            final_deployment.runtime_identity.deployment_record_id,
            final_deployment.record_id,
        )
        self.assertEqual(final_deployment.destination_health.status, "pass")
        self.assertEqual(final_deployment.destination_health.runtime_identity_status, "match")
        assert final_deployment.destination_health.observed_runtime_identity is not None
        self.assertEqual(
            final_deployment.destination_health.observed_runtime_identity.deployment_record_id,
            final_deployment.record_id,
        )
        verify_runtime_identity.assert_called_once()
        self.assertEqual(len(store.environment_inventories), 1)
        self.assertEqual(
            store.environment_inventories[0].deployment_record_id,
            final_deployment.record_id,
        )
        self.assertEqual(
            store.environment_inventories[0].post_deploy_update.evidence,
            post_deploy_result.override_evidence,
        )

    def test_apply_can_deploy_explicit_stored_artifact(self) -> None:
        self._apply_stored_artifact()

    def test_stale_replacement_refuses_ancestor_before_provider_writes(self) -> None:
        self._apply_stored_artifact(backwards=True)

    def test_explicit_rollback_can_replace_a_newer_build(self) -> None:
        self._apply_stored_artifact(backwards=True, rollback=True)

    def test_same_artifact_redeploy_keeps_the_historical_sender_contract(self) -> None:
        self._apply_stored_artifact(replay=True)

    def test_failed_forward_identity_does_not_relax_sender_check_on_retry(self) -> None:
        self._apply_stored_artifact(replay=True, failed_forward_retry=True)

    def _apply_stored_artifact(
        self,
        *,
        backwards: bool = False,
        rollback: bool = False,
        replay: bool = False,
        failed_forward_retry: bool = False,
    ) -> None:
        current_commit = ("b" if backwards else "a") * 40
        desired_commit = (
            current_commit
            if replay and not failed_forward_retry
            else ("a" if backwards else "b") * 40
        )
        fresh_manifest = _artifact_manifest(
            artifact_id="artifact-cm-fresh",
            source_commit=desired_commit,
            digest="sha256:fresh",
            odoo_install_modules=(
                "launchplane_settings",
                "disable_odoo_online",
                "cm_website",
            ),
        )
        profile = _profile()
        profile = profile.model_copy(
            update={
                "lanes": (
                    profile.lanes[0].model_copy(
                        update={
                            "odoo_data_policy": ProductOdooLaneDataPolicy(
                                requires_runtime_identity=False
                            )
                        }
                    ),
                )
            }
        )
        store = _Store(
            profile=profile,
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory().model_copy(
                update={
                    "source_git_ref": current_commit,
                    "artifact_identity": ArtifactIdentityReference(
                        artifact_id=fresh_manifest.artifact_id
                        if replay and not failed_forward_retry
                        else "artifact-cm-testing"
                    ),
                }
            ),
            artifact_manifests=(_artifact_manifest(source_commit=current_commit), fresh_manifest),
        )
        persisted_env = ""

        def _fetch_target_payload(**_: object) -> JsonValue:
            return {
                "name": "cm-testing",
                "sourceType": "raw",
                "composePath": "docker-compose.yml",
                "composeFile": "services: {}",
                "env": persisted_env
                or "\n".join(
                    (
                        *_DATABASE_ENV_LINES,
                        "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                        "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                        "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        "ODOO_INSTALL_MODULES=cm_website,legacy_theme",
                        "LAUNCHPLANE_RUNTIME_IDENTITY_JSON="
                        + json.dumps(
                            {
                                "product": profile.product,
                                "context": "cm",
                                "instance": "testing",
                                "artifact_id": fresh_manifest.artifact_id,
                                "source_git_ref": desired_commit,
                                "image_reference": f"{fresh_manifest.image.repository}@{fresh_manifest.image.digest}",
                            }
                        )
                        if replay
                        else "",
                    )
                ),
            }

        def _update_env(*, env_text: str, **_: object) -> None:
            nonlocal persisted_env
            persisted_env = env_text

        def post_deploy_outcome(**kwargs: object) -> OdooPostDeployResult:
            status: Literal["pass", "fail"] = "pass"
            error = ""
            if failed_forward_retry:
                from control_plane.dokploy import post_deploy as post_deploy_adapter

                evidence = {
                    "log_available": "true",
                    **dict.fromkeys(
                        post_deploy_adapter.ODOO_MODULE_UPDATE_REQUIRED_READBACK_MARKERS, "true"
                    ),
                    **dict.fromkeys(
                        post_deploy_adapter.ODOO_WEBSITE_BOOTSTRAP_REQUIRED_READBACK_MARKERS, "true"
                    ),
                    post_deploy_adapter.ODOO_COMPANY_EMAIL_CONTRACT_MARKER: "false",
                }
                try:
                    post_deploy_adapter.require_odoo_company_email_readback_evidence(
                        evidence,
                        allow_historical_contract=bool(kwargs["allow_historical_sender_contract"]),
                    )
                except post_deploy_adapter.OdooPostDeployReadbackFailure as refusal:
                    status = "fail"
                    error = str(refusal)
            return OdooPostDeployResult(
                context="cm",
                instance="testing",
                phase="deploy",
                post_deploy_status=status,
                error_message=error,
            )

        transport = Mock()
        transport.get_json.return_value = {
            "status": "behind" if backwards else "ahead",
            "base_commit": {"sha": current_commit},
            "merge_base_commit": {"sha": desired_commit if backwards else current_commit},
        }
        with (
            patch(
                "control_plane.product_reconcile.resolve_build_provenance_transport",
                return_value=transport,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                side_effect=_fetch_target_payload,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment({}),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
            ) as sync_source,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.ensure_compose_web_domain_route"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.fetch_dokploy_converted_compose_file",
                return_value=control_plane_dokploy.render_odoo_raw_compose_file(
                    hold_web_until_integration_readback=False,
                    image_reference="ghcr.io/cbusillo/odoo-tenant-cm@sha256:fresh",
                    domain_hosts=("cm-testing.shinycomputers.com",),
                    runtime_port=8069,
                ),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env",
                side_effect=_update_env,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.wait_for_target_deployment"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.execute_odoo_post_deploy",
                side_effect=post_deploy_outcome,
            ) as post_deploy,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.verify_odoo_stable_readiness",
                return_value=_verification_result(),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.wait_for_runtime_identity_healthcheck_with_retry"
            ) as verify_runtime_identity,
        ):
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product="odoo-tenant-cm",
                    instance="testing",
                    artifact_id="artifact-cm-fresh",
                    source_git_ref=desired_commit,
                ),
                dokploy_request=cast(DokployRequest, _request),
                rollback=rollback,
            )

        if backwards and not rollback:
            self.assertEqual(result.deploy_status, "fail")
            self.assertEqual(result.error_code, "lane_movement.ancestor_build")
            sync_source.assert_not_called()
            self.assertEqual(store.environment_inventories, [])
            failure = store.deployment_records[-1].failure
            assert failure is not None
            self.assertEqual(failure.code, result.error_code)
            return
        if failed_forward_retry:
            self.assertEqual(result.deploy_status, "fail")
            self.assertIn("company sender", result.error_message)
            self.assertEqual(store.environment_inventories, [])
            return
        self.assertEqual(result.deploy_status, "pass", result.error_message)
        self.assertEqual(
            post_deploy.call_args.kwargs["allow_historical_sender_contract"],
            rollback or (replay and not failed_forward_retry),
        )
        self.assertEqual(result.artifact_id, "artifact-cm-fresh")
        self.assertEqual(
            result.image_reference,
            "ghcr.io/cbusillo/odoo-tenant-cm@sha256:fresh",
        )
        self.assertIn("LAUNCHPLANE_ARTIFACT_ID=artifact-cm-fresh", persisted_env)
        persisted_env_map = control_plane_dokploy.parse_dokploy_env_text(persisted_env)
        self.assertEqual(
            persisted_env_map["ODOO_INSTALL_MODULES"],
            "launchplane_settings,disable_odoo_online,cm_website",
        )
        final_deployment = store.deployment_records[-1]
        self.assertEqual(final_deployment.source_git_ref, desired_commit)
        assert final_deployment.runtime_identity is not None
        self.assertEqual(final_deployment.runtime_identity.artifact_id, "artifact-cm-fresh")
        self.assertEqual(final_deployment.runtime_identity.source_git_ref, desired_commit)
        self.assertEqual(final_deployment.destination_health.runtime_identity_status, "unchecked")
        verify_runtime_identity.assert_not_called()
        self.assertEqual(sync_source.call_args.kwargs["compose_name"], "cm-testing")

    def test_apply_fails_required_runtime_identity_failures_before_inventory(self) -> None:
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
        )
        persisted_env = ""
        rendered_compose_file = control_plane_dokploy.render_odoo_raw_compose_file(
            hold_web_until_integration_readback=False,
            image_reference="ghcr.io/cbusillo/odoo-tenant-cm@sha256:artifact",
            domain_hosts=("cm-testing.shinycomputers.com",),
            runtime_port=8069,
        )
        observed_runtime_identity = RuntimeIdentity(
            product="odoo-tenant-cm",
            context="cm",
            instance="testing",
            deployment_record_id="deployment-stale",
            artifact_id="artifact-cm-testing",
            source_git_ref="abc1234",
        )
        mismatched_evidence = HealthcheckEvidence(
            verified=True,
            urls=("https://cm-testing.shinycomputers.com/launchplane/health",),
            timeout_seconds=120,
            status="fail",
            runtime_identity_status="mismatch",
            runtime_identity_detail="Runtime identity mismatched fields: deployment_record_id",
            observed_runtime_identity=observed_runtime_identity,
        )
        unverifiable_evidence = HealthcheckEvidence(
            verified=True,
            urls=("https://cm-testing.shinycomputers.com/launchplane/health",),
            timeout_seconds=120,
            status="fail",
            runtime_identity_status="unverifiable",
            runtime_identity_detail="socket timed out",
        )

        def _fetch_target_payload(**_: object) -> JsonValue:
            return {
                "name": "cm-testing",
                "sourceType": "raw",
                "composePath": "docker-compose.yml",
                "composeFile": rendered_compose_file,
                "env": persisted_env
                or "\n".join(
                    (
                        *_DATABASE_ENV_LINES,
                        "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                        "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                        "ODOO_DB_VOLUME=cm_testing_odoo_db",
                    )
                ),
            }

        def _update_env(*, env_text: str, **_: object) -> None:
            nonlocal persisted_env
            persisted_env = env_text

        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                side_effect=_fetch_target_payload,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment({}),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.ensure_compose_web_domain_route"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.fetch_dokploy_converted_compose_file",
                return_value=rendered_compose_file,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env",
                side_effect=_update_env,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.wait_for_target_deployment"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.execute_odoo_post_deploy",
                return_value=OdooPostDeployResult(
                    context="cm",
                    instance="testing",
                    phase="deploy",
                    post_deploy_status="pass",
                ),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.verify_odoo_stable_readiness",
                return_value=_verification_result(),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement._verify_required_runtime_identity_evidence",
                side_effect=(mismatched_evidence, unverifiable_evidence),
            ) as verify_runtime_identity,
        ):
            results = tuple(
                execute_odoo_stable_target_replacement_apply(
                    control_plane_root=Path("."),
                    record_store=store,
                    request=OdooStableTargetReplacementApplyRequest(
                        product="odoo-tenant-cm", instance="testing"
                    ),
                    dokploy_request=cast(DokployRequest, _request),
                )
                for _ in range(2)
            )

        self.assertTrue(all(result.deploy_status == "fail" for result in results))
        self.assertTrue(all(result.health_status == "fail" for result in results))
        self.assertTrue(
            all(
                "runtime identity verification failed" in result.error_message.lower()
                for result in results
            )
        )
        self.assertEqual(store.environment_inventories, [])
        self.assertEqual(store.release_tuples, [])
        failed_deployments = [
            record for record in store.deployment_records if record.deploy.status == "fail"
        ]
        self.assertEqual(
            [record.destination_health.runtime_identity_status for record in failed_deployments],
            ["mismatch", "unverifiable"],
        )
        self.assertEqual(
            failed_deployments[0].destination_health.observed_runtime_identity,
            observed_runtime_identity,
        )
        self.assertIsNone(failed_deployments[1].destination_health.observed_runtime_identity)
        self.assertEqual(verify_runtime_identity.call_count, 2)

    def test_apply_persists_post_deploy_failure_evidence(self) -> None:
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
            odoo_instance_override_record=OdooInstanceOverrideRecord(
                context="cm",
                instance="testing",
                source_label="test",
                config_parameters=(),
                website_bootstrap=OdooWebsiteBootstrapPayload(
                    tenant="cm",
                    name="Cell Mechanic",
                    canonical_url="https://old.example.com",
                    homepage_url="/cell-mechanic",
                    primary_page_xmlid="cm_website.website_page_cell_mechanic",
                    logo_path="addons/cm_website/static/src/img/cell_mechanic_logo_hi_res_v2.png",
                    logo_alt="Cell Mechanic",
                ),
                updated_at="2026-06-13T18:00:00Z",
            ),
        )
        persisted_env = ""
        rendered_compose_file = control_plane_dokploy.render_odoo_raw_compose_file(
            hold_web_until_integration_readback=False,
            image_reference="ghcr.io/cbusillo/odoo-tenant-cm@sha256:artifact",
            domain_hosts=("cm-testing.shinycomputers.com",),
            runtime_port=8069,
        )
        post_deploy_result = OdooPostDeployResult(
            context="cm",
            instance="testing",
            phase="deploy",
            post_deploy_status="fail",
            override_status="fail",
            override_record_found=True,
            override_payload_rendered=True,
            error_message="Odoo post-deploy readback failed.",
            override_evidence={
                "post_deploy_readback_log_available": "true",
                "post_deploy_readback_website_bootstrap_domain_matches_canonical": "false",
            },
        )

        def _fetch_target_payload(**_: object) -> JsonValue:
            return {
                "name": "cm-testing",
                "sourceType": "raw",
                "composePath": "docker-compose.yml",
                "composeFile": rendered_compose_file,
                "env": persisted_env
                or "\n".join(
                    (
                        *_DATABASE_ENV_LINES,
                        "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                        "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                        "ODOO_DB_VOLUME=cm_testing_odoo_db",
                    )
                ),
                "appName": "cm-testing",
                "serverId": "server-123",
                "deployments": [{"deploymentId": "deploy-123", "status": "done"}],
            }

        def _update_env(*, env_text: str, **_: object) -> None:
            nonlocal persisted_env
            persisted_env = env_text

        def _wait_for_deploy(**_: object) -> None:
            return None

        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                side_effect=_fetch_target_payload,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment({}),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source",
                return_value={"source_type": "raw", "changed": "true"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.render_odoo_raw_compose_file",
                return_value=rendered_compose_file,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.ensure_compose_web_domain_route"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.fetch_dokploy_converted_compose_file",
                return_value=rendered_compose_file,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env",
                side_effect=_update_env,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.wait_for_target_deployment",
                side_effect=_wait_for_deploy,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.execute_odoo_post_deploy",
                return_value=post_deploy_result,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.verify_odoo_stable_readiness"
            ) as verify_readiness,
        ):
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product="odoo-tenant-cm", instance="testing"
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(result.deploy_status, "fail")
        self.assertEqual(result.post_deploy_status, "fail")
        self.assertEqual(result.runtime_source["post_deploy_latest_deployment_key"], "deploy-123")
        verify_readiness.assert_not_called()
        final_deployment = store.deployment_records[-1]
        self.assertEqual(final_deployment.deploy.status, "fail")
        self.assertEqual(final_deployment.runtime_source, result.runtime_source)
        self.assertEqual(
            final_deployment.post_deploy_update.evidence,
            post_deploy_result.override_evidence,
        )
        self.assertEqual(
            final_deployment.post_deploy_update.evidence[
                "post_deploy_readback_website_bootstrap_domain_matches_canonical"
            ],
            "false",
        )

    def test_apply_fails_before_provider_mutation_when_required_artifact_modules_missing(
        self,
    ) -> None:
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
            artifact_manifest=_artifact_manifest(odoo_install_modules=("cm_website",)),
        )

        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ) as read_config,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "sourceType": "raw",
                    "composePath": "docker-compose.yml",
                    "composeFile": "services: {}",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                    "appName": "cm-testing",
                    "serverId": "server-123",
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env"
            ) as update_env,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ) as trigger_deploy,
        ):
            with self.assertRaises(click.ClickException) as error_context:
                execute_odoo_stable_target_replacement_apply(
                    control_plane_root=Path("."),
                    record_store=store,
                    request=OdooStableTargetReplacementApplyRequest(
                        product="odoo-tenant-cm", instance="testing"
                    ),
                    dokploy_request=cast(DokployRequest, _request),
                )

        self.assertIn(
            "artifact odoo_install_modules to declare required module(s)",
            str(error_context.exception),
        )
        self.assertIn("launchplane_settings", str(error_context.exception))
        self.assertIn("disable_odoo_online", str(error_context.exception))
        read_config.assert_called_once()
        update_env.assert_not_called()
        trigger_deploy.assert_not_called()

    def test_apply_fails_before_deploy_when_override_secret_env_is_missing(self) -> None:
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
            odoo_instance_override_record=OdooInstanceOverrideRecord(
                context="cm",
                instance="testing",
                addon_settings=(
                    OdooAddonSettingOverride(
                        addon="openai",
                        setting="api_key",
                        value=OdooOverrideValue(
                            source="secret_binding",
                            secret_binding_id="secret-openai-api-key",
                        ),
                    ),
                ),
                updated_at="2026-06-13T18:00:00Z",
            ),
        )
        rendered_compose_file = control_plane_dokploy.render_odoo_raw_compose_file(
            hold_web_until_integration_readback=False,
            image_reference="ghcr.io/cbusillo/odoo-tenant-cm@sha256:artifact",
            domain_hosts=("cm-testing.shinycomputers.com",),
            runtime_port=8069,
        )

        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "sourceType": "raw",
                    "composePath": "docker-compose.yml",
                    "composeFile": rendered_compose_file,
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                    "appName": "cm-testing",
                    "serverId": "server-123",
                    "deployments": [{"deploymentId": "deploy-123", "status": "done"}],
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment({}),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source",
                return_value={"source_type": "raw", "changed": "true"},
            ) as sync_source,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.render_odoo_raw_compose_file",
                return_value=rendered_compose_file,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.ensure_compose_web_domain_route"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.fetch_dokploy_converted_compose_file",
                return_value=rendered_compose_file,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env"
            ) as update_env,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ) as trigger_deploy,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.execute_odoo_post_deploy"
            ) as post_deploy,
        ):
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product="odoo-tenant-cm", instance="testing"
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(result.deploy_status, "fail")
        self.assertIn(
            "Odoo target replacement requires override secret env key(s) before deployment",
            result.error_message,
        )
        self.assertIn("ODOO_OVERRIDE_SECRET__ADDON__OPENAI__API_KEY", result.error_message)
        self.assertEqual(result.error_code, "deploy_blocked.override_secret_keys_missing")
        self.assertEqual(
            result.error_detail_keys, ("ODOO_OVERRIDE_SECRET__ADDON__OPENAI__API_KEY",)
        )
        sync_source.assert_not_called()
        update_env.assert_not_called()
        trigger_deploy.assert_not_called()
        post_deploy.assert_not_called()

    def test_apply_requests_destructive_restore_for_upstream_restore_mode(self) -> None:
        profile = _opw_profile_with_prelaunch_policy(enabled=True)
        manifest = _artifact_manifest(
            artifact_id="artifact-opw-testing",
            source_commit="0f9a123",
            digest="sha256:opw",
        ).model_copy(
            update={
                "image": ArtifactImageReference(
                    repository="ghcr.io/cbusillo/odoo-tenant-opw", digest="sha256:opw"
                )
            }
        )
        store = _Store(
            profile=profile,
            target_record=_opw_target_record(),
            target_id_record=_opw_target_id_record(),
            inventory=EnvironmentInventory(
                context="opw",
                instance="prod",
                artifact_identity=ArtifactIdentityReference(artifact_id="artifact-opw-testing"),
                source_git_ref="0f9a123",
                deploy=DeploymentEvidence(
                    status="pass",
                    target_type="compose",
                    target_name="opw-prod",
                    deploy_mode="dokploy-compose-api",
                ),
                updated_at="2026-05-10T00:00:00Z",
                deployment_record_id="deployment-opw-prod",
            ),
            artifact_manifest=manifest,
        )
        persisted_env = ""
        resolved_env = dict(_UPSTREAM_RESTORE_ENV)

        def _fetch_target_payload(**_: object) -> JsonValue:
            return {
                "name": "opw-prod",
                "sourceType": "raw",
                "composePath": "docker-compose.yml",
                "composeFile": "services: {}",
                "env": persisted_env
                or "\n".join(
                    (
                        *_DATABASE_ENV_LINES,
                        "ODOO_DATA_VOLUME=opw_prod_odoo_data",
                        "ODOO_LOG_VOLUME=opw_prod_odoo_logs",
                        "ODOO_DB_VOLUME=opw_prod_odoo_db",
                    )
                ),
            }

        def _update_env(*, env_text: str, **_: object) -> None:
            nonlocal persisted_env
            persisted_env = env_text

        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                side_effect=_fetch_target_payload,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-opw", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(resolved_env),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
            ) as sync_source,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.ensure_compose_web_domain_route"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.fetch_dokploy_converted_compose_file",
                return_value=control_plane_dokploy.render_odoo_raw_compose_file(
                    hold_web_until_integration_readback=False,
                    image_reference="ghcr.io/cbusillo/odoo-tenant-opw@sha256:opw",
                    domain_hosts=("opw-prod.shinycomputers.com",),
                    runtime_port=8069,
                ),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env",
                side_effect=_update_env,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.wait_for_target_deployment"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.execute_odoo_post_deploy",
                return_value=OdooPostDeployResult(
                    context="opw",
                    instance="prod",
                    phase="deploy",
                    post_deploy_status="pass",
                ),
            ) as post_deploy,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.verify_odoo_stable_readiness",
                return_value=OdooVerificationResult(
                    health_status="pass",
                    canonical_status="pass",
                    logo_status="pass",
                    evidence=OdooVerificationEvidence(),
                ),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.wait_for_runtime_identity_healthcheck_with_retry",
                side_effect=_matching_runtime_identity_healthcheck,
            ),
        ):
            # A value that vanishes after the plan read must stop execution
            # before replacing the target or starting its restore schedule.
            resolved_env.pop("ODOO_UPSTREAM_HOST")
            missing_source_result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product="odoo-tenant-opw",
                    instance="prod",
                    allow_empty_data=True,
                    data_source_mode="upstream_restore",
                    confirmation="restore opw upstream",
                ),
                dokploy_request=_request,
            )
            self.assertEqual(missing_source_result.deploy_status, "fail")
            self.assertIn("ODOO_UPSTREAM_HOST", missing_source_result.error_message)
            self.assertEqual(persisted_env, "")
            sync_source.assert_not_called()
            post_deploy.assert_not_called()
            resolved_env.update(_UPSTREAM_RESTORE_ENV)
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product="odoo-tenant-opw",
                    instance="prod",
                    allow_empty_data=True,
                    data_source_mode="upstream_restore",
                    confirmation="restore opw upstream",
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(result.deploy_status, "pass")
        self.assertTrue(post_deploy.call_args.kwargs["run_destructive_restore"])
        applied_env = control_plane_dokploy.parse_dokploy_env_text(persisted_env)
        for key, value in _UPSTREAM_RESTORE_ENV.items():
            self.assertEqual(applied_env.get(key), value)

    def _apply_upstream_restore(
        self,
        *,
        override_record: OdooInstanceOverrideRecord | None,
        post_deploy_results: tuple[OdooPostDeployResult, ...],
        after_restore: Callable[[_Store], None] | None = None,
        protected: bool = False,
        live: bool = False,
        test_instance: str = "prod",
        mutate_before_restore: Callable[[_Store], None] | None = None,
        supply_proof: bool = True,
        mutate_proof: Callable[[_Store], None] | None = None,
        mutate_before_write: Callable[[_Store], None] | None = None,
        public_hosts: tuple[str, ...] = (),
        real_post_deploy: bool = False,
        restore_schedule_upsert: Callable[[], dict[str, str]] | None = None,
        external_checkpoint: Callable[[str], None] | None = None,
        fresh_generation: FreshOdooTestingGeneration | None = None,
        route_writes: list[dict[str, object]] | None = None,
        revoke_on_pending: bool = False,
        provider_extra_env: tuple[str, ...] = (),
        ordinary_deploy: bool = False,
        before_apply: Callable[[_Store], None] | None = None,
    ) -> tuple[OdooStableTargetReplacementApplyResult, Mock, Mock, _Store]:
        profile = _opw_profile_with_prelaunch_policy(enabled=True)
        if live:
            profile.production_use = "live"
        if protected:
            profile.lanes[0].odoo_data_policy.data_authority = "authoritative"
        profile.lanes[0].instance = test_instance
        manifest = _artifact_manifest(
            artifact_id="artifact-opw-testing",
            source_commit="0f9a123",
            digest="sha256:opw",
        ).model_copy(
            update={
                "image": ArtifactImageReference(
                    repository="ghcr.io/cbusillo/odoo-tenant-opw", digest="sha256:opw"
                )
            }
        )
        store = _Store(
            profile=profile,
            target_record=_opw_target_record().model_copy(
                update={"instance": test_instance, "public_hosts": public_hosts}
            ),
            target_id_record=_opw_target_id_record().model_copy(update={"instance": test_instance}),
            inventory=EnvironmentInventory(
                context="opw",
                instance=test_instance,
                artifact_identity=ArtifactIdentityReference(artifact_id="artifact-opw-testing"),
                source_git_ref="0f9a123",
                deploy=DeploymentEvidence(
                    status="pass",
                    target_type="compose",
                    target_name="opw-prod",
                    deploy_mode="dokploy-compose-api",
                ),
                updated_at="2026-05-10T00:00:00Z",
                deployment_record_id="deployment-opw-prod",
            ),
            artifact_manifest=manifest,
            odoo_instance_override_record=override_record,
        )
        if protected or live:
            from tests.test_odoo_prod_backup_restore import BACKUP_ROOT, FILESTORE_PATH

            store.runtime_environment_records[0].env["ODOO_BACKUP_ROOT"] = BACKUP_ROOT + "/"
            store.runtime_environment_records[0].env["ODOO_FILESTORE_PATH"] = (
                " " + FILESTORE_PATH + "/ "
            )

        def capture_provider(**kwargs: object) -> dict[str, object]:
            from tests.test_odoo_prod_backup_gate import _passing_backup_capture_evidence

            evidence = _passing_backup_capture_evidence()
            evidence.update(
                {key: kwargs[key] for key in ("backup_nonce", "backup_record_id", "database_name")}
            )
            return evidence if supply_proof else {}

        def verify_provider(**kwargs: object) -> dict[str, object]:
            from tests.test_odoo_prod_backup_gate import _passing_verification_evidence

            evidence = _passing_verification_evidence()
            evidence.update(
                {
                    key: kwargs[key]
                    for key in ("verification_nonce", "backup_record_id", "database_name")
                }
            )
            return evidence

        def checkpoint(phase: str) -> None:
            if external_checkpoint is not None:
                external_checkpoint(phase)
            if phase == TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE:
                if mutate_proof is not None:
                    mutate_proof(store)
                if mutate_before_write is not None:
                    mutate_before_write(store)

        post_deploy_iterator = iter(post_deploy_results)

        def post_deploy_provider(**kwargs: object) -> OdooPostDeployResult:
            result = next(post_deploy_iterator)
            if kwargs["run_destructive_restore"] and after_restore is not None:
                after_restore(store)
            return result

        persisted_env = ""
        resolved_env = dict(_UPSTREAM_RESTORE_ENV)
        volume_prefix = f"opw_{test_instance}" if ordinary_deploy else "opw_prod"
        volumes = {
            "ODOO_DATA_VOLUME": f"{volume_prefix}_odoo_data",
            "ODOO_LOG_VOLUME": f"{volume_prefix}_odoo_logs",
            "ODOO_DB_VOLUME": f"{volume_prefix}_odoo_db",
        }
        if ordinary_deploy:
            resolved_env.update(volumes)

        def _fetch_target_payload(**_: object) -> JsonValue:
            return {
                "name": "opw-prod",
                "appName": "opw-prod-app",
                "serverId": "fixture-server",
                "sourceType": "raw",
                "composePath": "docker-compose.yml",
                "composeFile": "services: {}",
                "env": persisted_env
                or "\n".join(
                    (
                        *_DATABASE_ENV_LINES,
                        *provider_extra_env,
                        *(f"{key}={value}" for key, value in volumes.items()),
                    )
                ),
            }

        def _update_env(*, env_text: str, **_: object) -> None:
            nonlocal persisted_env
            persisted_env = env_text
            store.last_provider_env = control_plane_dokploy.parse_dokploy_env_text(env_text)

        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.read_current_testing_generation",
                side_effect=lambda *_args, **_kwargs: (
                    fresh_generation.model_copy(update={"non_use_invalidated": True})
                    if revoke_on_pending
                    and fresh_generation is not None
                    and store.deployment_records
                    else fresh_generation
                ),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.fresh_testing_authority_sha256",
                return_value="a" * 64,
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_post_deploy.run_compose_odoo_backup_gate",
                side_effect=capture_provider,
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_post_deploy.run_compose_odoo_backup_verification",
                side_effect=verify_provider,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                side_effect=_fetch_target_payload,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-opw", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(resolved_env),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.ensure_compose_web_domain_route",
                side_effect=lambda **kwargs: (
                    route_writes.append(kwargs) if route_writes is not None else None
                ),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.fetch_dokploy_converted_compose_file",
                return_value=control_plane_dokploy.render_odoo_raw_compose_file(
                    hold_web_until_integration_readback=False,
                    image_reference="ghcr.io/cbusillo/odoo-tenant-opw@sha256:opw",
                    domain_hosts=("opw-prod.shinycomputers.com",),
                    runtime_port=8069,
                ),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env",
                side_effect=_update_env,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.wait_for_target_deployment",
                side_effect=(
                    (lambda **_: mutate_before_restore(store)) if mutate_before_restore else None
                ),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.execute_odoo_post_deploy",
                side_effect=execute_odoo_post_deploy if real_post_deploy else post_deploy_provider,
            ) as post_deploy,
            patch(
                "control_plane.workflows.odoo_post_deploy.dokploy_source.read_control_plane_dokploy_source_of_truth",
                return_value=control_plane_dokploy.DokploySourceOfTruth(
                    schema_version=1,
                    targets=(
                        control_plane_dokploy.DokployTargetDefinition(
                            context="opw",
                            instance=test_instance,
                            target_id="compose-opw",
                            target_name="opw-prod",
                        ),
                    ),
                ),
            ),
            patch("control_plane.dokploy.api.find_matching_dokploy_schedule", return_value=None),
            patch(
                "control_plane.dokploy.api.upsert_dokploy_schedule",
                side_effect=(lambda **_: restore_schedule_upsert())
                if restore_schedule_upsert
                else None,
            ),
            patch("control_plane.dokploy.api.latest_deployment_for_schedule", return_value=None),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.verify_odoo_stable_readiness",
                return_value=OdooVerificationResult(
                    health_status="pass",
                    canonical_status="pass",
                    logo_status="pass",
                    evidence=OdooVerificationEvidence(),
                ),
            ) as verify,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.wait_for_runtime_identity_healthcheck_with_retry",
                side_effect=_matching_runtime_identity_healthcheck,
            ),
        ):
            if before_apply is not None:
                before_apply(store)
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product="odoo-tenant-opw",
                    instance=test_instance,
                    allow_empty_data=not ordinary_deploy,
                    data_source_mode="existing" if ordinary_deploy else "upstream_restore",
                    confirmation="restore opw upstream",
                ),
                dokploy_request=cast(DokployRequest, _request),
                provider_effect_checkpoint=checkpoint,
            )

        return result, post_deploy, verify, store

    def test_source_outage_before_production_dispatch_creates_no_failed_delivery(self) -> None:
        from control_plane.lane_movement import LaneMovementRefused
        from control_plane.workflows import odoo_stable_target_replacement as replacement

        for check in ("require_forward_lane_build", "require_forward_build"):
            with self.subTest(check=check):
                captured: list[_Store] = []
                identity = (
                    "LAUNCHPLANE_RUNTIME_IDENTITY_JSON="
                    + json.dumps(
                        {
                            "product": "odoo-tenant-opw",
                            "context": "opw",
                            "instance": "prod",
                            "artifact_id": "old-artifact",
                            "source_git_ref": "old-source",
                        }
                    ),
                )
                with (
                    patch.object(
                        replacement,
                        check,
                        side_effect=LaneMovementRefused("source_order_unavailable"),
                    ) as source_check,
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
                    ) as dispatch,
                    self.assertRaises(LaneMovementRefused),
                ):
                    self._apply_upstream_restore(
                        override_record=None,
                        post_deploy_results=(),
                        live=True,
                        ordinary_deploy=True,
                        before_apply=captured.append,
                        provider_extra_env=identity if check == "require_forward_build" else (),
                    )
                source_check.assert_called_once()
                dispatch.assert_not_called()
                store = captured[0]
                self.assertEqual(store.deployment_records, [])
                self.assertEqual(store.environment_inventories, [])
                self.assertEqual(store.backup_records, {})

    def test_source_outage_before_testing_dispatch_keeps_failed_record(self) -> None:
        from control_plane.lane_movement import LaneMovementRefused

        captured: list[_Store] = []
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.require_forward_lane_build",
                side_effect=LaneMovementRefused("source_order_unavailable"),
            ),
            self.assertRaises(LaneMovementRefused),
        ):
            self._apply_upstream_restore(
                override_record=None,
                post_deploy_results=(),
                test_instance="testing",
                ordinary_deploy=True,
                before_apply=captured.append,
            )
        record = captured[0].deployment_records[-1]
        self.assertEqual(record.deploy.status, "fail")
        assert record.failure is not None
        self.assertEqual(
            record.failure.code,
            LaneMovementRefused("source_order_unavailable").record_failure().code,
        )

    def test_restore_intent_survives_failures_without_override_evidence(self) -> None:
        from control_plane.testing_restore_prerequisite import incomplete_testing_restore

        errors = (
            None,
            SystemExit("fixture worker crash"),
            OdooTargetReplacementStageError("post_deploy_setup_failed", "fixture failure"),
            OdooProviderEffectUncertainError("fixture uncertain effect"),
            DurableOperationAuthorizationDeniedError(
                code="operation_authorization_revoked", message="fixture denial"
            ),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__), TemporaryDirectory() as directory:
                captured: list[_Store] = []

                def fail_after_restore(store: _Store) -> None:
                    captured.append(store)
                    if error is not None:
                        raise error

                def apply() -> object:
                    return self._apply_upstream_restore(
                        override_record=None,
                        post_deploy_results=(
                            OdooPostDeployResult(
                                context="opw",
                                instance="testing",
                                phase="restore",
                                post_deploy_status="fail",
                                error_message="fixture failure",
                            ),
                        ),
                        after_restore=fail_after_restore,
                        test_instance="testing",
                    )

                if error is None:
                    apply()
                else:
                    with self.assertRaises(type(error)):
                        apply()
                record = captured[0].deployment_records[-1]
                store = PostgresRecordStore(
                    database_url=f"sqlite+pysqlite:///{Path(directory) / 'records.sqlite'}"
                )
                try:
                    store.ensure_schema()
                    store.write_deployment_record(record)
                    store.write_dokploy_target_id_record(
                        captured[0].read_dokploy_target_id_record(
                            context_name=record.context, instance_name=record.instance
                        )
                    )
                    self.assertEqual(
                        incomplete_testing_restore(
                            store, context=record.context, instance=record.instance
                        ),
                        record,
                    )
                finally:
                    store.close()

        # Completion comes from the real apply record writer as well; optional
        # override evidence is not a prerequisite for resuming ordinary deploys.
        _, _, _, completed = self._apply_upstream_restore(
            override_record=None,
            test_instance="testing",
            post_deploy_results=(
                OdooPostDeployResult(
                    context="opw",
                    instance="testing",
                    phase="restore",
                    post_deploy_status="pass",
                ),
            ),
        )
        with TemporaryDirectory() as directory:
            store = PostgresRecordStore(
                database_url=f"sqlite+pysqlite:///{Path(directory) / 'records.sqlite'}"
            )
            try:
                store.ensure_schema()
                for record in completed.deployment_records:
                    store.write_deployment_record(record)
                store.write_dokploy_target_id_record(
                    completed.read_dokploy_target_id_record(
                        context_name="opw", instance_name="testing"
                    )
                )
                self.assertIsNone(
                    incomplete_testing_restore(store, context="opw", instance="testing")
                )
            finally:
                store.close()

    def test_drill_restore_record_identifies_its_selected_database(self) -> None:
        from uuid import uuid4
        from tests.test_odoo_testing_restore import generation
        from control_plane.testing_restore_prerequisite import incomplete_testing_restore

        fresh = generation().model_copy(
            update={
                "product": "odoo-tenant-opw",
                "context": "opw",
                "target_id": "compose-opw",
                "reconcile_requested_at": generation().prepared_at,
                "drill_database": "lp_drill_" + uuid4().hex,
            }
        )
        _, _, _, store = self._apply_upstream_restore(
            override_record=_opw_website_override_record().model_copy(
                update={"instance": "testing"}
            ),
            post_deploy_results=(
                OdooPostDeployResult(
                    context="opw", instance="testing", phase="restore", post_deploy_status="fail"
                ),
            ),
            test_instance="testing",
            fresh_generation=fresh,
        )
        failed = store.deployment_records[-1]
        assert failed.resolved_target is not None
        selected = fresh.model_copy(
            update={
                "completed_at": failed.deploy.finished_at,
                "target_id": failed.resolved_target.target_id,
            }
        )
        restored = selected.model_copy(update={"drill_database": ""})
        with TemporaryDirectory() as directory:
            records = PostgresRecordStore(
                database_url=f"sqlite+pysqlite:///{Path(directory) / 'records.sqlite'}"
            )
            try:
                records.ensure_schema()
                records.write_deployment_record(failed)
                records.write_dokploy_target_id_record(
                    store.read_dokploy_target_id_record(
                        context_name=fresh.context, instance_name=fresh.instance
                    )
                )
                self.assertEqual(
                    incomplete_testing_restore(
                        records, context=fresh.context, instance=fresh.instance, generation=selected
                    ),
                    failed,
                )
                self.assertIsNone(
                    incomplete_testing_restore(
                        records, context=fresh.context, instance=fresh.instance, generation=restored
                    )
                )
            finally:
                records.close()

    def test_fresh_restore_retires_unused_secret_pointers(self) -> None:
        from tests.test_odoo_testing_restore import generation

        key = "ODOO_OVERRIDE_SECRET__ADDON__SHOPIFY__API_TOKEN"
        fresh = generation().model_copy(
            update={
                "product": "odoo-tenant-opw",
                "context": "opw",
                "target_id": "compose-opw",
                "reconcile_requested_at": generation().prepared_at,
                "omitted_runtime_keys": (key,),
            }
        )
        override = _opw_website_override_record().model_copy(update={"instance": "testing"})
        original_plan = build_odoo_stable_target_replacement_plan

        for selected in (fresh.model_copy(update={"omitted_runtime_keys": ()}), fresh):
            with self.subTest(omitted=bool(selected.omitted_runtime_keys)):

                def seed_retirement(**kwargs: Any) -> OdooStableTargetReplacementPlan:
                    store = kwargs["record_store"]
                    store.runtime_environment_records = tuple(
                        record.model_copy(
                            update={"schema_version": 2, "retired_provider_keys": (key,)}
                        )
                        if record.scope == "instance"
                        else record
                        for record in store.runtime_environment_records
                    )
                    return original_plan(**kwargs)

                with patch(
                    "control_plane.workflows.odoo_stable_target_replacement.build_odoo_stable_target_replacement_plan",
                    side_effect=seed_retirement,
                ):
                    result, post_deploy, _, store = self._apply_upstream_restore(
                        override_record=override,
                        post_deploy_results=(
                            OdooPostDeployResult(
                                context="opw",
                                instance="testing",
                                phase="restore",
                                post_deploy_status="pass",
                                override_evidence=_prefix_post_deploy_readback_evidence(
                                    {
                                        "testing_copy_sanitized": "true",
                                        "integration_readback_ok": "true",
                                        "odoo_restore_completed": "true",
                                    }
                                ),
                            ),
                        ),
                        test_instance="testing",
                        fresh_generation=selected,
                        provider_extra_env=(key + "=obsolete-external-value",),
                    )
                    self.assertEqual(result.deploy_status, "pass")
                    self.assertNotIn(key, store.last_provider_env)
                    self.assertEqual(store.odoo_instance_override_record, override)
                    post_deploy.assert_called_once()

    def test_completed_testing_generation_deploy_omits_recorded_restore_inputs(self) -> None:
        from tests.test_odoo_testing_restore import generation

        fresh = generation().model_copy(
            update={
                "product": "odoo-tenant-opw",
                "context": "opw",
                "target_id": "compose-opw",
                "completed_at": generation().prepared_at,
            }
        )
        source = {
            key: value
            for key, value in _UPSTREAM_RESTORE_ENV.items()
            if key.startswith(("ODOO_UPSTREAM_", "DATA_WORKFLOW_SSH_"))
        }
        result, post_deploy, _, store = self._apply_upstream_restore(
            override_record=None,
            post_deploy_results=(
                OdooPostDeployResult(
                    context=fresh.context,
                    instance=fresh.instance,
                    phase="deploy",
                    post_deploy_status="pass",
                ),
            ),
            test_instance="testing",
            fresh_generation=fresh,
            provider_extra_env=tuple(f"{key}={value}" for key, value in source.items()),
            ordinary_deploy=True,
        )
        self.assertEqual(result.deploy_status, "pass", result.error_code)
        self.assertFalse(post_deploy.call_args.kwargs["run_destructive_restore"])
        self.assertFalse(source.keys() & store.last_provider_env.keys())

    def test_fresh_restore_finishes_only_with_sanitized_post_deploy_readback(self) -> None:
        from tests.test_odoo_testing_restore import generation

        fresh = generation().model_copy(
            update={
                "product": "odoo-tenant-opw",
                "context": "opw",
                "target_id": "compose-opw",
                "domain_host": urlsplit(
                    _opw_profile_with_prelaunch_policy(enabled=True).lanes[0].base_url
                ).hostname,
                "reconcile_requested_at": "2026-10-15T00:00:00Z",
                "certificate_type": "letsencrypt",
            }
        )
        markers = {
            "testing_copy_sanitized": "true",
            "integration_readback_ok": "true",
            "odoo_restore_completed": "true",
        }
        override = _opw_website_override_record().model_copy(
            update={"instance": "testing"}, deep=True
        )
        assert override.website_bootstrap is not None
        override.website_bootstrap.canonical_url = "https://retained.example.invalid"
        for missing in (None, *markers):
            with self.subTest(missing=missing):
                route_writes: list[dict[str, object]] = []
                readback = {key: value for key, value in markers.items() if key != missing}
                passed = OdooPostDeployResult(
                    context="opw",
                    instance="testing",
                    phase="restore",
                    post_deploy_status="pass",
                    override_evidence=_prefix_post_deploy_readback_evidence(readback),
                    website_bootstrap_included=True,
                )
                observed: list[_Store] = []
                if missing is not None:
                    with self.assertRaises(OdooTargetReplacementStageError) as caught:
                        self._apply_upstream_restore(
                            override_record=override,
                            post_deploy_results=(passed,),
                            test_instance="testing",
                            fresh_generation=fresh,
                            route_writes=route_writes,
                            mutate_before_restore=observed.append,
                        )
                    self.assertEqual(caught.exception.code, "fresh_testing_restore_unverified")
                    self.assertFalse(observed[0].environment_inventories)
                    self.assertFalse(observed[0].release_tuples)
                    self.assertIsNone(observed[0].fresh_generation)
                else:
                    result, post_deploy, _verify, store = self._apply_upstream_restore(
                        override_record=override,
                        post_deploy_results=(passed,),
                        test_instance="testing",
                        fresh_generation=fresh,
                        route_writes=route_writes,
                        provider_extra_env=tuple(
                            f"{key}={value}"
                            for key, value in _UPSTREAM_RESTORE_ENV.items()
                            if key.startswith(("ODOO_UPSTREAM_", "DATA_WORKFLOW_SSH_"))
                        ),
                    )
                    self.assertEqual(result.deploy_status, "pass")
                    self.assertEqual(store.odoo_instance_override_record, override)
                    rendered = json.loads(
                        base64.b64decode(
                            store.last_provider_env["ODOO_INSTANCE_OVERRIDES_PAYLOAD_B64"]
                        )
                    )
                    self.assertEqual(
                        rendered["website_bootstrap"]["canonical_url"],
                        store.profile.lanes[0].base_url,
                    )
                    self.assertTrue(store.environment_inventories)
                    self.assertTrue(store.release_tuples)
                    assert store.fresh_generation is not None
                    self.assertTrue(store.fresh_generation.completed_at)
                    self.assertEqual(
                        post_deploy.call_args.kwargs["fresh_testing_generation"], fresh
                    )
                    post_deploy.assert_called_once()
                    self.assertEqual(
                        post_deploy.call_args.kwargs["fresh_restore_source_environment"],
                        {
                            key: value
                            for key, value in _UPSTREAM_RESTORE_ENV.items()
                            if key.startswith(("ODOO_UPSTREAM_", "DATA_WORKFLOW_SSH_"))
                        },
                    )
                    self.assertFalse(
                        any(
                            key.startswith(("ODOO_UPSTREAM_", "DATA_WORKFLOW_SSH_"))
                            for key in store.last_provider_env
                        )
                    )

                self.assertTrue(route_writes)
                self.assertTrue(
                    all(
                        write.get("certificate_type") == fresh.certificate_type
                        for write in route_writes
                    )
                )

    def test_fresh_restore_preflights_forbidden_overrides_and_rechecks_plan_drift(self) -> None:
        from control_plane.contracts.odoo_target_replacement_failures import (
            OdooFreshTestingIntentRefusedError,
        )
        from tests.test_odoo_testing_restore import generation
        from control_plane.integration_readback import INTEGRATION_FAMILIES

        fresh = generation().model_copy(
            update={
                "product": "odoo-tenant-opw",
                "context": "opw",
                "target_id": "compose-opw",
                "reconcile_requested_at": "2026-10-15T00:00:00Z",
            }
        )
        valid = _opw_website_override_record().model_copy(update={"instance": "testing"})
        integration_key = next(
            key for family in INTEGRATION_FAMILIES for key in family.config_parameters
        )
        for key in (integration_key, "google_analytics.private_fixture", "shopify"):
            invalid = valid.model_copy(
                update={
                    "config_parameters": (
                        OdooConfigParameterOverride(
                            key=key,
                            value=OdooOverrideValue(
                                source="literal", value="private-override-value"
                            ),
                        ),
                    )
                }
            )
            if key == "shopify":
                from control_plane.odoo_instance_overrides import SHOPIFY_REQUIRED_SETTINGS

                invalid = valid.model_copy(
                    update={
                        "addon_settings": tuple(
                            OdooAddonSettingOverride(
                                addon="shopify",
                                setting=setting,
                                value=OdooOverrideValue(
                                    source="literal", value="fixture-" + setting
                                ),
                            )
                            for setting in SHOPIFY_REQUIRED_SETTINGS
                        ),
                    }
                )
            for drift in (False, True):
                with self.subTest(key=key, drift=drift):
                    stores: list[_Store] = []
                    plans: list[OdooStableTargetReplacementPlan] = []
                    effects: list[str] = []

                    def plan_then_change(**kwargs: object) -> OdooStableTargetReplacementPlan:
                        store = cast(_Store, kwargs["record_store"])
                        stores.append(store)
                        plan = build_odoo_stable_target_replacement_plan(**kwargs)  # type: ignore[arg-type]
                        plans.append(plan)
                        if drift:
                            store.odoo_instance_override_record = invalid
                        return plan

                    with patch(
                        "control_plane.workflows.odoo_stable_target_replacement.build_odoo_stable_target_replacement_plan",
                        side_effect=plan_then_change,
                    ):
                        if drift:
                            result, post_deploy, _, _ = self._apply_upstream_restore(
                                override_record=valid,
                                post_deploy_results=(),
                                test_instance="testing",
                                fresh_generation=fresh,
                                external_checkpoint=effects.append,
                            )
                            self.assertEqual(result.deploy_status, "fail")
                            self.assertEqual(
                                result.error_code,
                                OdooFreshTestingIntentRefusedError.code,
                            )
                            post_deploy.assert_not_called()
                            assert stores[0].deployment_records[-1].failure is not None
                            self.assertEqual(
                                stores[0].deployment_records[-1].failure.code, result.error_code
                            )
                        else:
                            with self.assertRaises(OdooTargetReplacementStageError):
                                self._apply_upstream_restore(
                                    override_record=invalid,
                                    post_deploy_results=(),
                                    test_instance="testing",
                                    fresh_generation=fresh,
                                    external_checkpoint=effects.append,
                                )
                            self.assertEqual(plans[0].plan_status, "blocked")
                        self.assertFalse(effects)
                        self.assertFalse(stores[0].last_provider_env)
                        self.assertFalse(stores[0].environment_inventories)
                        self.assertNotIn("private-override-value", str(plans))
                        self.assertNotIn(
                            "private-override-value", str(stores[0].deployment_records)
                        )

    def test_fresh_restore_post_deploy_drift_publishes_classified_failure(self) -> None:
        from control_plane.contracts.odoo_target_replacement_failures import (
            OdooFreshTestingIntentRefusedError,
        )
        from tests.test_odoo_testing_restore import generation

        stores: list[_Store] = []
        effects: list[str] = []

        def change_override(store: _Store) -> None:
            stores.append(store)
            effects.clear()
            assert store.odoo_instance_override_record is not None
            store.odoo_instance_override_record = store.odoo_instance_override_record.model_copy(
                update={
                    "config_parameters": (
                        OdooConfigParameterOverride(
                            key="google_analytics.private_fixture",
                            value=OdooOverrideValue(
                                source="literal", value="private-override-value"
                            ),
                        ),
                    )
                }
            )

        with self.assertRaises(OdooFreshTestingIntentRefusedError) as caught:
            self._apply_upstream_restore(
                override_record=_opw_website_override_record().model_copy(
                    update={"instance": "testing"}
                ),
                post_deploy_results=(),
                test_instance="testing",
                fresh_generation=generation().model_copy(
                    update={
                        "product": "odoo-tenant-opw",
                        "context": "opw",
                        "target_id": "compose-opw",
                        "reconcile_requested_at": "2026-10-15T00:00:00Z",
                    }
                ),
                mutate_before_restore=change_override,
                external_checkpoint=effects.append,
                real_post_deploy=True,
            )
        failure = stores[0].deployment_records[-1].failure
        assert failure is not None
        self.assertEqual(failure.code, caught.exception.code)
        self.assertEqual(_unexpected_error_code(caught.exception), failure.code)
        self.assertEqual(stores[0].deployment_records[-1].deploy.status, "fail")
        self.assertFalse(stores[0].environment_inventories)
        self.assertFalse(effects)
        self.assertNotIn("private-override-value", str(stores[0].deployment_records))

    def test_fresh_restore_schedule_and_runtime_use_the_same_generation_canonical(self) -> None:
        from tests.test_odoo_testing_restore import generation
        from control_plane.odoo_testing_restore import fresh_testing_restore_spec
        from typing import Any

        lane = _opw_profile_with_prelaunch_policy(enabled=True).lanes[0]
        fresh = generation().model_copy(
            update={
                "product": "odoo-tenant-opw",
                "context": lane.context,
                "target_id": "compose-opw",
                "domain_host": urlsplit(lane.base_url).hostname,
                "reconcile_requested_at": "queued",
                "non_use_tracking_started_at": generation().prepared_at,
            }
        )
        override = _opw_website_override_record().model_copy(
            update={"instance": "testing"}, deep=True
        )
        assert override.website_bootstrap is not None
        override.website_bootstrap.canonical_url = "https://retained.example.invalid"
        schedules: list[dict[str, Any]] = []

        def capture_spec(**kwargs: Any) -> dict[str, object]:
            spec = fresh_testing_restore_spec(**kwargs)
            schedules.append(spec)
            return spec

        def run_schedule(**kwargs: Any) -> dict[str, str]:
            return {
                key: "true"
                for key in (
                    "odoo_module_update_completed",
                    "odoo_module_update_image_match",
                    "odoo_module_update_modules_configured",
                    "testing_copy_sanitized",
                    "integration_readback_ok",
                    "odoo_restore_completed",
                    "log_available",
                    "testing_copy_runtime_isolated",
                    "testing_copy_pre_registry_sanitized",
                )
            }

        with (
            patch("control_plane.dokploy.host_package.ensure_schedule_host_package"),
            patch(
                "control_plane.dokploy.post_deploy.run_manual_data_schedule",
                side_effect=run_schedule,
            ),
            patch(
                "control_plane.odoo_testing_restore.fresh_testing_restore_spec",
                side_effect=capture_spec,
            ),
        ):
            result, _, _, store = self._apply_upstream_restore(
                override_record=override,
                post_deploy_results=(),
                test_instance="testing",
                fresh_generation=fresh,
                revoke_on_pending=True,
                real_post_deploy=True,
            )
        self.assertEqual(result.deploy_status, "pass", result.error_message)
        self.assertTrue(schedules)
        runtime = store.last_provider_env["ODOO_INSTANCE_OVERRIDES_PAYLOAD_B64"]
        for spec in schedules:
            self.assertEqual(spec["expected_overrides_payload"], runtime)
            self.assertEqual(
                spec["workflow_environment"]["ODOO_INSTANCE_OVERRIDES_PAYLOAD_B64"], runtime
            )
        self.assertEqual(
            json.loads(base64.b64decode(runtime))["website_bootstrap"]["canonical_url"],
            lane.base_url,
        )
        assert store.odoo_instance_override_record is not None
        self.assertEqual(
            store.odoo_instance_override_record.website_bootstrap, override.website_bootstrap
        )

    def test_real_restore_schedule_does_not_trigger_after_authorization_revocation(self) -> None:
        from control_plane.contracts.durable_operation_authorization import (
            DurableOperationAuthorization,
        )
        from control_plane.durable_operation_authorization import DurableOperationAuthorizationGuard
        from tests.support.durable_operations import (
            durable_operation_authorization_payload,
            durable_operation_policy_record,
        )

        authorization = durable_operation_authorization_payload(
            action="odoo_target_replacement_apply.execute",
            managed_rule_id="opw-prod-replace",
            product="odoo-tenant-opw",
            context="opw",
            instances=("prod",),
        )
        policy = durable_operation_policy_record(authorization)
        guard = DurableOperationAuthorizationGuard(
            authorization=DurableOperationAuthorization.model_validate(authorization),
            policy_record_reader=lambda: policy,
        )
        phases: list[str] = []

        def checkpoint(phase: str) -> None:
            phases.append(phase)
            if phase in {
                TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE,
                TARGET_REPLACEMENT_DESTRUCTIVE_RESTORE,
            }:
                guard.recheck_provider_effect(phase)
            else:
                guard.checkpoint_provider_effect(phase)

        def revoke() -> dict[str, str]:
            nonlocal policy
            policy = durable_operation_policy_record(revision=43)
            return {"scheduleId": "fixture-restore"}

        with (
            patch("control_plane.dokploy.api.read_dokploy_schedule_baseline", return_value=[]),
            patch("control_plane.dokploy.api.dokploy_request") as trigger,
        ):
            with self.assertRaises(DurableOperationAuthorizationDeniedError) as caught:
                self._apply_upstream_restore(
                    override_record=None,
                    post_deploy_results=(),
                    protected=True,
                    real_post_deploy=True,
                    restore_schedule_upsert=revoke,
                    external_checkpoint=checkpoint,
                )
            self.assertEqual(caught.exception.code, "operation_authorization_revoked")
            self.assertIn(TARGET_REPLACEMENT_DESTRUCTIVE_RESTORE, phases)
            trigger.assert_not_called()

    def test_authoritative_replacement_consumes_exact_backup_and_restore_proof(self) -> None:
        passed = OdooPostDeployResult(
            context="opw",
            instance="prod",
            phase="restore",
            post_deploy_status="pass",
        )
        result, restore, _verify, store = self._apply_upstream_restore(
            override_record=None,
            post_deploy_results=(passed,),
            protected=True,
        )
        self.assertEqual(result.deploy_status, "pass")
        self.assertTrue(restore.call_args.kwargs["run_destructive_restore"])
        backup = store.backup_records[result.runtime_source["backup_record_id"]]
        verification = store.backup_records[result.runtime_source["backup_verification_record_id"]]
        self.assertEqual(verification.evidence["backup_record_id"], backup.record_id)
        self.assertEqual(
            result.runtime_source["database_dump_sha256"],
            verification.evidence["database_dump_sha256"],
        )
        self.assertEqual(
            result.runtime_source["backup_verification_nonce"],
            verification.evidence["verification_nonce"],
        )

    def test_authoritative_replacement_refuses_missing_or_mismatched_proof_before_effects(
        self,
    ) -> None:
        def wrong_lane(store: _Store) -> None:
            next(
                record
                for record in store.backup_records.values()
                if record.source == BACKUP_GATE_SOURCE
            ).context = "another-lane"

        def wrong_backup(store: _Store) -> None:
            next(
                record
                for record in store.backup_records.values()
                if record.source == BACKUP_VERIFICATION_SOURCE
            ).evidence["backup_record_id"] = "another-backup"

        def failed_integrity(store: _Store) -> None:
            next(
                record
                for record in store.backup_records.values()
                if record.source == BACKUP_VERIFICATION_SOURCE
            ).evidence["pg_restore_status"] = "fail"

        for supply, mutation in (
            (False, None),
            (True, wrong_lane),
            (True, wrong_backup),
            (True, failed_integrity),
        ):
            with self.subTest(supply=supply, mutation=mutation):
                result, restore, verify, store = self._apply_upstream_restore(
                    override_record=None,
                    post_deploy_results=(),
                    protected=True,
                    supply_proof=supply,
                    mutate_proof=mutation,
                )
                self.assertEqual(result.deploy_status, "fail")
                self.assertEqual(
                    result.error_code, deploy_blocked_code("backup_restore_proof_required")
                )
                restore.assert_not_called()
                verify.assert_not_called()
                self.assertEqual(store.environment_inventories, [])
                self.assertIn(result.runtime_source["backup_record_id"], store.backup_records)

    def test_authoritative_replacement_rechecks_proof_at_first_provider_write(self) -> None:
        def invalidate(store: _Store) -> None:
            next(
                record
                for record in store.backup_records.values()
                if record.source == BACKUP_VERIFICATION_SOURCE
            ).status = "fail"

        result, restore, verify, store = self._apply_upstream_restore(
            override_record=None,
            post_deploy_results=(),
            protected=True,
            mutate_before_write=invalidate,
        )
        self.assertEqual(result.deploy_status, "fail")
        self.assertEqual(result.error_code, deploy_blocked_code("backup_restore_proof_required"))
        restore.assert_not_called()
        verify.assert_not_called()
        self.assertEqual(store.environment_inventories, [])

    def test_live_production_replacement_captures_proof_with_restorable_policy(self) -> None:
        passed = OdooPostDeployResult(
            context="opw", instance="prod", phase="restore", post_deploy_status="pass"
        )
        result, restore, _verify, store = self._apply_upstream_restore(
            override_record=None,
            post_deploy_results=(passed,),
            live=True,
        )
        self.assertEqual(result.deploy_status, "pass")
        self.assertIn(result.runtime_source["backup_record_id"], store.backup_records)
        self.assertTrue(restore.call_args.kwargs["run_destructive_restore"])

    def test_authoritative_testing_replacement_captures_and_verifies_its_backup(self) -> None:
        passed = OdooPostDeployResult(
            context="opw", instance="testing", phase="restore", post_deploy_status="pass"
        )
        result, _restore, _verify, store = self._apply_upstream_restore(
            override_record=None,
            post_deploy_results=(passed,),
            protected=True,
            test_instance="testing",
        )
        self.assertEqual(result.deploy_status, "pass")
        self.assertEqual(
            store.backup_records[result.runtime_source["backup_record_id"]].instance, "testing"
        )

    def test_each_replacement_captures_new_proof(self) -> None:
        passed = OdooPostDeployResult(
            context="opw", instance="prod", phase="restore", post_deploy_status="pass"
        )
        results = [
            self._apply_upstream_restore(
                override_record=None, post_deploy_results=(passed,), protected=True
            )[0]
            for _ in range(2)
        ]
        self.assertTrue(all(result.deploy_status == "pass" for result in results))
        self.assertNotEqual(
            results[0].runtime_source["backup_record_id"],
            results[1].runtime_source["backup_record_id"],
        )

    def test_replacement_stops_if_proof_changes_between_deploy_and_restore(self) -> None:
        def change_proof(store: _Store) -> None:
            next(
                record
                for record in store.backup_records.values()
                if record.source == BACKUP_VERIFICATION_SOURCE
            ).evidence["database_dump_sha256"] = "d" * 64

        observed: list[_Store] = []

        def mutate(store: _Store) -> None:
            observed.append(store)
            change_proof(store)

        with self.assertRaises(OdooTargetReplacementStageError) as caught:
            self._apply_upstream_restore(
                override_record=None,
                post_deploy_results=(),
                protected=True,
                mutate_before_restore=mutate,
            )
        self.assertEqual(
            caught.exception.code, deploy_blocked_code("backup_restore_proof_required")
        )
        self.assertEqual(observed[0].deployment_records[-1].deploy.status, "fail")
        self.assertEqual(observed[0].environment_inventories, [])

    def test_restored_site_finishes_website_setup_after_proof_changes(self) -> None:
        def invalidate(store: _Store) -> None:
            next(
                record
                for record in store.backup_records.values()
                if record.source == BACKUP_VERIFICATION_SOURCE
            ).status = "fail"

        passed = OdooPostDeployResult(
            context="opw", instance="prod", phase="restore", post_deploy_status="pass"
        )
        result, post_deploy, verify, _store = self._apply_upstream_restore(
            override_record=_opw_website_override_record(),
            post_deploy_results=(passed, passed),
            protected=True,
            after_restore=invalidate,
        )
        self.assertEqual(result.deploy_status, "pass")
        self.assertFalse(post_deploy.call_args.kwargs["run_destructive_restore"])
        verify.assert_called_once()

    def test_public_upstream_restore_requires_deploy_website_intent_before_effects(self) -> None:
        website = _opw_website_override_record()
        for record in (
            None,
            website.model_copy(update={"website_bootstrap": None}),
            website.model_copy(update={"apply_on": ("promotion",)}),
            website.model_copy(update={"apply_on": ("restore",)}),
        ):
            with self.subTest(record=record):
                effects = Mock()
                with self.assertRaises(OdooTargetReplacementStageError) as caught:
                    self._apply_upstream_restore(
                        override_record=record,
                        post_deploy_results=(
                            OdooPostDeployResult(
                                context="opw",
                                instance="prod",
                                phase="restore",
                                post_deploy_status="pass",
                            ),
                        ),
                        public_hosts=("public.example.test",),
                        external_checkpoint=effects,
                    )
                self.assertEqual(
                    caught.exception.code, "plan_not_ready.compose_or_override_render_failed"
                )
                effects.assert_not_called()

    def test_public_restore_rechecks_website_intent_after_planning(self) -> None:
        effects = Mock()
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement._read_odoo_instance_override_record",
                side_effect=(_opw_website_override_record(), None),
            ),
            self.assertRaises(OdooTargetReplacementStageError) as caught,
        ):
            self._apply_upstream_restore(
                override_record=_opw_website_override_record(),
                post_deploy_results=(),
                public_hosts=("public.example.test",),
                external_checkpoint=effects,
            )
        self.assertEqual(caught.exception.code, "plan_not_ready.compose_or_override_render_failed")
        effects.assert_not_called()

    def test_restore_applies_website_bootstrap_before_verification(self) -> None:
        passed = OdooPostDeployResult(
            context="opw", instance="prod", phase="deploy", post_deploy_status="pass"
        )
        result, post_deploy, verify, _store = self._apply_upstream_restore(
            override_record=_opw_website_override_record(),
            post_deploy_results=(passed, passed),
            public_hosts=("public.example.test",),
        )

        self.assertEqual(result.deploy_status, "pass")
        self.assertEqual(post_deploy.call_count, 2)
        restore_call, bootstrap_call = post_deploy.call_args_list
        self.assertTrue(restore_call.kwargs["run_destructive_restore"])
        self.assertEqual(restore_call.kwargs["request"].phase, "restore")
        self.assertFalse(bootstrap_call.kwargs["run_destructive_restore"])
        self.assertEqual(bootstrap_call.kwargs["request"].phase, "deploy")
        verify.assert_called_once()
        self.assertEqual(verify.call_args.kwargs["base_url"], "https://public.example.test")

    def test_failed_website_bootstrap_after_restore_is_recorded_before_verification(
        self,
    ) -> None:
        passed = OdooPostDeployResult(
            context="opw", instance="prod", phase="restore", post_deploy_status="pass"
        )
        failed = OdooPostDeployResult(
            context="opw",
            instance="prod",
            phase="deploy",
            post_deploy_status="fail",
            error_message="website bootstrap readback failed",
        )
        result, post_deploy, verify, store = self._apply_upstream_restore(
            override_record=_opw_website_override_record(),
            post_deploy_results=(passed, failed),
        )

        self.assertEqual(result.deploy_status, "fail")
        self.assertIn("deploy-phase post-deploy after restore failed", result.error_message)
        self.assertIn("website bootstrap readback failed", result.error_message)
        self.assertEqual(post_deploy.call_count, 2)
        verify.assert_not_called()
        self.assertEqual(store.deployment_records[-1].deploy.status, "fail")
        self.assertEqual(store.environment_inventories, [])

    def test_apply_blocks_managed_runtime_secret_without_safety_policy(self) -> None:
        store = _Store(
            profile=_profile_with_runtime_secret(),
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
        )
        store.secret_bindings = (
            SecretBinding(
                binding_id="secret-odoo-db-password-binding",
                secret_id="secret-odoo-db-password",
                integration="runtime_environment",
                binding_key="ODOO_DB_PASSWORD",
                context="cm",
                instance="testing",
                status="configured",
                created_at="2026-05-05T22:45:00Z",
                updated_at="2026-05-05T22:45:00Z",
            ),
        )

        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "sourceType": "raw",
                    "composePath": "docker-compose.yml",
                    "composeFile": "services: {}",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment({"ODOO_DB_PASSWORD": "managed-secret-value"}),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
            ) as sync_source,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env"
            ) as update_env,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ) as trigger_deploy,
        ):
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product="odoo-tenant-cm", instance="testing"
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(result.deploy_status, "fail")
        self.assertIn("Runtime key-safety policy is unavailable", result.error_message)
        sync_source.assert_not_called()
        update_env.assert_not_called()
        trigger_deploy.assert_not_called()

    def test_apply_reports_disabled_runtime_secret_binding_key(self) -> None:
        store = _Store(
            profile=_profile_with_runtime_secret(),
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
        )
        store.secret_bindings = (
            SecretBinding(
                binding_id="secret-odoo-db-password-binding",
                secret_id="secret-odoo-db-password",
                integration="runtime_environment",
                binding_key="ODOO_DB_PASSWORD",
                context="cm",
                instance="testing",
                status="disabled",
                created_at="2026-05-05T22:45:00Z",
                updated_at="2026-05-05T22:45:00Z",
            ),
        )
        store.runtime_key_safety_policy_records = (
            RuntimeKeySafetyPolicyRecord(
                record_id="runtime-key-safety-policy-test",
                status="active",
                source="test",
                updated_at="2026-05-05T22:45:00Z",
                rules=(
                    RuntimeSecretSafetyRule(
                        binding_key="ODOO_DB_PASSWORD",
                        secret_class="testing",
                        allowed_contexts=("cm",),
                        allowed_instances=("testing",),
                    ),
                ),
            ),
        )

        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "sourceType": "raw",
                    "composePath": "docker-compose.yml",
                    "composeFile": "services: {}",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment({"ODOO_DB_PASSWORD": "managed-secret-value"}),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
            ) as sync_source,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env"
            ) as update_env,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ) as trigger_deploy,
        ):
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product="odoo-tenant-cm", instance="testing"
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(result.deploy_status, "fail")
        self.assertIn("binding_disabled", result.error_message)
        self.assertIn("ODOO_DB_PASSWORD", result.error_message)
        sync_source.assert_not_called()
        update_env.assert_not_called()
        trigger_deploy.assert_not_called()

    def test_apply_reports_unclassified_runtime_secret_binding_key(self) -> None:
        store = _Store(
            profile=_profile_with_runtime_secret(),
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
        )
        store.secret_bindings = (
            SecretBinding(
                binding_id="secret-odoo-db-password-binding",
                secret_id="secret-odoo-db-password",
                integration="runtime_environment",
                binding_key="ODOO_DB_PASSWORD",
                context="cm",
                instance="",
                status="configured",
                created_at="2026-05-05T22:45:00Z",
                updated_at="2026-05-05T22:45:00Z",
            ),
        )
        store.runtime_key_safety_policy_records = (
            RuntimeKeySafetyPolicyRecord(
                record_id="runtime-key-safety-policy-test",
                status="active",
                source="test",
                updated_at="2026-05-05T22:45:00Z",
                rules=(
                    RuntimeSecretSafetyRule(
                        binding_key="OTHER_PASSWORD",
                        secret_class="testing",
                        allowed_contexts=("cm",),
                        allowed_instances=("testing",),
                    ),
                ),
            ),
        )

        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "sourceType": "raw",
                    "composePath": "docker-compose.yml",
                    "composeFile": "services: {}",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment({"ODOO_DB_PASSWORD": "managed-secret-value"}),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
            ) as sync_source,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env"
            ) as update_env,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ) as trigger_deploy,
        ):
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product="odoo-tenant-cm", instance="testing"
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(result.deploy_status, "fail")
        self.assertIn("unclassified_binding", result.error_message)
        self.assertIn("ODOO_DB_PASSWORD", result.error_message)
        sync_source.assert_not_called()
        update_env.assert_not_called()
        trigger_deploy.assert_not_called()

    def test_apply_checks_an_override_secret_the_profile_does_not_declare(self) -> None:
        # The replacement carries the override's secret-backed PrintNode key even though
        # the product profile declares no runtime secret, so key safety must see it.
        override_secret_key = "ODOO_OVERRIDE_SECRET__ADDON__PRINTNODE__API_KEY"
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
            odoo_instance_override_record=OdooInstanceOverrideRecord(
                context="cm",
                instance="testing",
                addon_settings=(
                    OdooAddonSettingOverride(
                        addon="printnode",
                        setting="api_key",
                        value=OdooOverrideValue(
                            source="secret_binding",
                            secret_binding_id="secret-printnode-api-key",
                        ),
                    ),
                ),
                updated_at="2026-09-30T05:00:00Z",
            ),
        )
        store.secret_bindings = (
            SecretBinding(
                binding_id="secret-printnode-api-key",
                secret_id="secret-printnode",
                integration="runtime_environment",
                binding_key=override_secret_key,
                context="cm",
                instance="testing",
                status="configured",
                created_at="2026-09-30T05:00:00Z",
                updated_at="2026-09-30T05:00:00Z",
            ),
        )
        store.runtime_key_safety_policy_records = (
            RuntimeKeySafetyPolicyRecord(
                record_id="runtime-key-safety-policy-test",
                status="active",
                source="test",
                updated_at="2026-09-30T05:00:00Z",
                rules=(
                    RuntimeSecretSafetyRule(
                        binding_key="OTHER_PASSWORD",
                        secret_class="testing",
                        allowed_contexts=("cm",),
                        allowed_instances=("testing",),
                    ),
                ),
            ),
        )

        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "sourceType": "raw",
                    "composePath": "docker-compose.yml",
                    "composeFile": "services: {}",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment({override_secret_key: "production-printnode-key"}),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
            ) as sync_source,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env"
            ) as update_env,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ) as trigger_deploy,
        ):
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product="odoo-tenant-cm", instance="testing"
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(result.deploy_status, "fail")
        self.assertIn("unclassified_binding", result.error_message)
        self.assertIn(override_secret_key, result.error_message)
        self.assertNotIn("production-printnode-key", result.error_message)
        sync_source.assert_not_called()
        update_env.assert_not_called()
        trigger_deploy.assert_not_called()

    def test_apply_refuses_missing_inputs_and_unrecorded_provider_keys_before_provider_writes(
        self,
    ) -> None:
        # (provider-only key, site value for ODOO_DB_NAME, blocker keys the plan names)
        for key, site_values, blocker_keys in (
            ("", {"ODOO_DB_NAME": ""}, None),
            ("ODOO_WEB_HOST_PORT", {}, ("ODOO_WEB_HOST_PORT",)),
            # A profile declaration alone does not keep a provider-only value.
            ("ODOO_WORKERS", {}, ("ODOO_WORKERS",)),
            ("ADDON_FEATURE", {}, ("ADDON_FEATURE",)),
            # A name that is not an env-key name is counted but never echoed.
            ("addon_feature", {}, ()),
        ):
            with self.subTest(key=key):
                profile = _profile()
                store = _Store(
                    profile=profile,
                    target_record=_target_record(),
                    target_id_record=_target_id_record(),
                    inventory=_inventory(),
                )
                store.runtime_environment_records = tuple(
                    record.model_copy(
                        update={"schema_version": 2, "retired_provider_keys": ("LEGACY_PASSWORD",)}
                    )
                    if record.scope == "instance"
                    else record
                    for record in store.runtime_environment_records
                )
                provider_env = "\n".join(
                    (
                        *_DATABASE_ENV_LINES,
                        "LEGACY_PASSWORD=old-provider-secret",
                        "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                        "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                        "ODOO_DB_VOLUME=cm_testing_odoo_db",
                    )
                )
                if key:
                    provider_env += f"\n{key}=18069"
                with (
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                        return_value=("host", "token"),
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                        return_value={"name": "cm-testing", "env": provider_env},
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                        return_value={"deploymentId": "deploy-123", "status": "success"},
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                        return_value=_site_environment(site_values),
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
                    ) as sync_source,
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.ensure_compose_web_domain_route"
                    ) as ensure_domain,
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env"
                    ) as update_env,
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
                    ) as trigger_deploy,
                ):
                    plan = build_odoo_stable_target_replacement_plan(
                        control_plane_root=Path("."),
                        record_store=store,
                        request=OdooStableTargetReplacementRequest(
                            product=profile.product, instance="testing"
                        ),
                        dokploy_request=cast(DokployRequest, _request),
                    )
                    if blocker_keys is None:
                        # Values still need execution's pre-provider checks after a ready plan.
                        self.assertEqual(plan.plan_status, "ready")
                        result = execute_odoo_stable_target_replacement_apply(
                            control_plane_root=Path("."),
                            record_store=store,
                            request=OdooStableTargetReplacementApplyRequest(
                                product=profile.product, instance="testing"
                            ),
                            dokploy_request=_request,
                        )
                        self.assertEqual(result.deploy_status, "fail")
                        self.assertIn("ODOO_DB_NAME", result.error_message)
                    else:
                        self.assertEqual(plan.blocker_codes, ("provider_keys_unrecorded",))
                        self.assertEqual(
                            plan.blocker_keys.get("provider_keys_unrecorded", ()), blocker_keys
                        )
                        with self.assertRaises(click.ClickException) as refusal:
                            execute_odoo_stable_target_replacement_apply(
                                control_plane_root=Path("."),
                                record_store=store,
                                request=OdooStableTargetReplacementApplyRequest(
                                    product=profile.product, instance="testing"
                                ),
                                dokploy_request=_request,
                            )
                        self.assertEqual(store.deployment_records, [])
                        stage_error = cast(OdooTargetReplacementStageError, refusal.exception)
                        self.assertEqual(
                            stage_error.code, "plan_not_ready.provider_keys_unrecorded"
                        )
                        self.assertIn("1 provider-only env key(s)", str(refusal.exception))
                        self.assertNotIn(key, str(refusal.exception))
                        self.assertNotIn("18069", plan.model_dump_json())
                sync_source.assert_not_called()
                ensure_domain.assert_not_called()
                update_env.assert_not_called()
                trigger_deploy.assert_not_called()

    def test_apply_records_runtime_key_safety_pass_evidence(self) -> None:
        store = _Store(
            profile=_profile_with_runtime_secret(),
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
            odoo_instance_override_record=OdooInstanceOverrideRecord(
                context="cm",
                instance="testing",
                addon_settings=(
                    OdooAddonSettingOverride(
                        addon="openai",
                        setting="api_key",
                        value=OdooOverrideValue(
                            source="secret_binding",
                            secret_binding_id="secret-openai-api-key",
                        ),
                    ),
                ),
                updated_at="2026-06-13T18:00:00Z",
            ),
        )
        store.secret_bindings = (
            SecretBinding(
                binding_id="secret-odoo-db-password-binding",
                secret_id="secret-odoo-db-password",
                integration="runtime_environment",
                binding_key="ODOO_DB_PASSWORD",
                context="cm",
                instance="testing",
                status="configured",
                created_at="2026-05-05T22:45:00Z",
                updated_at="2026-05-05T22:45:00Z",
            ),
            SecretBinding(
                binding_id="secret-unrelated-token-binding",
                secret_id="secret-unrelated-token",
                integration="runtime_environment",
                binding_key="UNRELATED_TOKEN",
                context="cm",
                instance="testing",
                status="disabled",
                created_at="2026-05-05T22:45:00Z",
                updated_at="2026-05-05T22:45:00Z",
            ),
        )
        store.runtime_key_safety_policy_records = (
            RuntimeKeySafetyPolicyRecord(
                record_id="runtime-key-safety-policy-test",
                status="active",
                source="test",
                updated_at="2026-05-05T22:45:00Z",
                rules=(
                    RuntimeSecretSafetyRule(
                        binding_key="ODOO_DB_PASSWORD",
                        secret_class="testing",
                        allowed_contexts=("cm",),
                        allowed_instances=("testing",),
                    ),
                ),
            ),
        )
        persisted_env = control_plane_dokploy.serialize_dokploy_env_text(
            {
                "ODOO_DB_NAME": "test_db",
                "ODOO_DB_USER": "test_user",
                "ODOO_DATA_VOLUME": "cm_testing_odoo_data",
                "ODOO_LOG_VOLUME": "cm_testing_odoo_logs",
                "ODOO_DB_VOLUME": "cm_testing_odoo_db",
                "ODOO_OVERRIDE_SECRET__ADDON__OPENAI__API_KEY": "fake-override-secret",
            }
        )

        def _fetch_target_payload(**_: object) -> JsonValue:
            return {
                "name": "cm-testing",
                "sourceType": "raw",
                "composePath": "docker-compose.yml",
                "composeFile": "services: {}",
                "env": persisted_env
                or "\n".join(
                    (
                        *_DATABASE_ENV_LINES,
                        "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                        "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                        "ODOO_DB_VOLUME=cm_testing_odoo_db",
                    )
                ),
            }

        def _update_env(*, env_text: str, **_: object) -> None:
            nonlocal persisted_env
            persisted_env = env_text

        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                side_effect=_fetch_target_payload,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment({"ODOO_DB_PASSWORD": "managed-secret-value"}),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.ensure_compose_web_domain_route"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.fetch_dokploy_converted_compose_file",
                return_value=control_plane_dokploy.render_odoo_raw_compose_file(
                    hold_web_until_integration_readback=False,
                    image_reference="ghcr.io/cbusillo/odoo-tenant-cm@sha256:artifact",
                    domain_hosts=("cm-testing.shinycomputers.com",),
                    runtime_port=8069,
                ),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env",
                side_effect=_update_env,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.wait_for_target_deployment"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.execute_odoo_post_deploy",
                return_value=OdooPostDeployResult(
                    context="cm",
                    instance="testing",
                    phase="deploy",
                    post_deploy_status="pass",
                ),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.verify_odoo_stable_readiness",
                return_value=_verification_result(),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.wait_for_runtime_identity_healthcheck_with_retry",
                side_effect=_matching_runtime_identity_healthcheck,
            ),
        ):
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product="odoo-tenant-cm", instance="testing"
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(result.deploy_status, "pass")
        self.assertIn("ODOO_DB_PASSWORD=managed-secret-value", persisted_env)
        self.assertIn("ODOO_DATA_VOLUME=cm_testing_odoo_data", persisted_env)
        self.assertIn(
            "ODOO_OVERRIDE_SECRET__ADDON__OPENAI__API_KEY=fake-override-secret", persisted_env
        )
        final_deployment = store.deployment_records[-1]
        self.assertEqual(final_deployment.runtime_source["runtime_key_safety_required"], "True")
        self.assertEqual(final_deployment.runtime_source["runtime_key_safety_status"], "pass")
        self.assertEqual(
            final_deployment.runtime_source["runtime_key_safety_policy_record_id"],
            "runtime-key-safety-policy-test",
        )

    def test_apply_refuses_explicit_artifact_source_mismatch(self) -> None:
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
        )
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
        ):
            with self.assertRaisesRegex(click.ClickException, "source ref does not match"):
                execute_odoo_stable_target_replacement_apply(
                    control_plane_root=Path("."),
                    record_store=store,
                    request=OdooStableTargetReplacementApplyRequest(
                        product="odoo-tenant-cm",
                        instance="testing",
                        artifact_id="artifact-cm-testing",
                        source_git_ref="wrong-sha",
                    ),
                    dokploy_request=cast(DokployRequest, _request),
                )

    def test_apply_refuses_artifact_from_another_product_repository(self) -> None:
        foreign_manifest = _artifact_manifest(artifact_id="artifact-foreign")
        foreign_manifest.image.repository = "ghcr.io/cbusillo/other-product"
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
            artifact_manifests=(_artifact_manifest(), foreign_manifest),
        )
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
        ):
            with self.assertRaisesRegex(click.ClickException, "does not match product profile"):
                execute_odoo_stable_target_replacement_apply(
                    control_plane_root=Path("."),
                    record_store=store,
                    request=OdooStableTargetReplacementApplyRequest(
                        product="odoo-tenant-cm",
                        instance="testing",
                        artifact_id="artifact-foreign",
                        source_git_ref="abc1234",
                    ),
                    dokploy_request=cast(DokployRequest, _request),
                )

    def test_apply_rechecks_expected_current_artifact_before_provider_effects(self) -> None:
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
        )
        provider_effects: list[str] = []
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
        ):
            with self.assertRaisesRegex(
                OdooTargetReplacementStageError, "ready replacement plan"
            ) as raised:
                execute_odoo_stable_target_replacement_apply(
                    control_plane_root=Path("."),
                    record_store=store,
                    request=OdooStableTargetReplacementApplyRequest(
                        product="odoo-tenant-cm",
                        instance="testing",
                        expected_current_artifact_id="artifact-before-worker-claim",
                    ),
                    dokploy_request=cast(DokployRequest, _request),
                    provider_effect_checkpoint=provider_effects.append,
                )
        self.assertEqual(raised.exception.code, "plan_not_ready.current_artifact_changed")

        self.assertEqual(provider_effects, [])

    def test_apply_refuses_blocked_plan(self) -> None:
        with self.assertRaises(OdooTargetReplacementStageError) as raised:
            execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=_Store(),
                request=OdooStableTargetReplacementApplyRequest(
                    product="odoo-tenant-cm", instance="testing"
                ),
            )
        # The code names the first blocker; the message keeps the human text.
        self.assertEqual(raised.exception.code, "plan_not_ready.target_record_missing")
        self.assertIn("no Dokploy target record", str(raised.exception))
        self.assertEqual(raised.exception.detail_keys, ())

    def test_stage_error_keeps_only_env_key_names(self) -> None:
        error = OdooTargetReplacementStageError(
            "plan_not_ready.runtime_keys_undeclared",
            "message",
            ("ODOO_DB_NAME", "addon_feature", "1BAD", "SECRET=value", "", "ODOO_DB_NAME"),
        )
        self.assertEqual(error.detail_keys, ("ODOO_DB_NAME",))
        many = tuple(f"KEY_{index:02d}" for index in range(40))
        self.assertEqual(
            OdooTargetReplacementStageError("code", "message", many).detail_keys, many[:32]
        )


class OdooStableTargetReplacementOdooVersionTests(unittest.TestCase):
    def _apply(
        self,
        *,
        declare_odoo_version: bool,
        manifest_odoo_version: str,
        site_values: dict[str, str],
        provider_odoo_version: str = "",
        retire_odoo_version: bool = False,
    ) -> tuple[dict[str, str], dict[str, str]]:
        profile = _profile()
        if declare_odoo_version:
            profile = profile.model_copy(
                update={
                    "expected_config": ProductExpectedConfigProfile(
                        runtime_environment_keys=(
                            *profile.expected_config.runtime_environment_keys,
                            ProductRuntimeConfigRequirement(key="ODOO_VERSION"),
                        )
                    )
                }
            )
        artifact_manifest = _artifact_manifest()
        if manifest_odoo_version:
            artifact_manifest = artifact_manifest.model_copy(
                update={
                    "build_flags": ArtifactBuildFlags(
                        values={"odoo_version": manifest_odoo_version}
                    )
                }
            )
        store = _Store(
            profile=profile,
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
            artifact_manifest=artifact_manifest,
        )
        if retire_odoo_version:
            store.runtime_environment_records = tuple(
                record.model_copy(
                    update={"schema_version": 2, "retired_provider_keys": ("ODOO_VERSION",)}
                )
                if record.scope == "instance"
                else record
                for record in store.runtime_environment_records
            )
        persisted_env = ""
        rendered_compose_file = control_plane_dokploy.render_odoo_raw_compose_file(
            hold_web_until_integration_readback=False,
            image_reference="ghcr.io/cbusillo/odoo-tenant-cm@sha256:artifact",
            domain_hosts=("cm-testing.shinycomputers.com",),
            runtime_port=8069,
        )

        def _fetch_target_payload(**_: object) -> JsonValue:
            return {
                "name": "cm-testing",
                "sourceType": "raw",
                "composePath": "docker-compose.yml",
                "composeFile": rendered_compose_file,
                "env": persisted_env
                or "\n".join(
                    (
                        *_DATABASE_ENV_LINES,
                        "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                        "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                        "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        *(
                            (f"ODOO_VERSION={provider_odoo_version}",)
                            if provider_odoo_version
                            else ()
                        ),
                    )
                ),
                "appName": "cm-testing",
                "serverId": "server-123",
                "deployments": [{"deploymentId": "deploy-123", "status": "done"}],
            }

        def _update_env(*, env_text: str, **_: object) -> None:
            nonlocal persisted_env
            persisted_env = env_text

        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                side_effect=_fetch_target_payload,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(site_values),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source",
                return_value={"source_type": "raw", "changed": "true"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.render_odoo_raw_compose_file",
                return_value=rendered_compose_file,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.ensure_compose_web_domain_route"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.fetch_dokploy_converted_compose_file",
                return_value=rendered_compose_file,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env",
                side_effect=_update_env,
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.wait_for_target_deployment"
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.execute_odoo_post_deploy",
                return_value=OdooPostDeployResult(
                    context="cm",
                    instance="testing",
                    phase="deploy",
                    post_deploy_status="pass",
                ),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.verify_odoo_stable_readiness",
                return_value=_verification_result(),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.wait_for_runtime_identity_healthcheck_with_retry",
                side_effect=_matching_runtime_identity_healthcheck,
            ),
        ):
            result = execute_odoo_stable_target_replacement_apply(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementApplyRequest(
                    product="odoo-tenant-cm", instance="testing"
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(result.deploy_status, "pass")
        return control_plane_dokploy.parse_dokploy_env_text(persisted_env), result.runtime_source

    def test_a_provider_only_odoo_version_is_replaced_by_the_artifact_version(self) -> None:
        env_map, runtime_source = self._apply(
            declare_odoo_version=False,
            manifest_odoo_version="19.0",
            site_values={},
            provider_odoo_version="18.0",
        )

        self.assertEqual(env_map["ODOO_VERSION"], "19.0")
        self.assertEqual(runtime_source["artifact_odoo_version"], "19.0")

    def test_a_retired_odoo_version_stays_retired_with_an_artifact_version(self) -> None:
        env_map, runtime_source = self._apply(
            declare_odoo_version=False,
            manifest_odoo_version="19.0",
            site_values={},
            provider_odoo_version="18.0",
            retire_odoo_version=True,
        )

        self.assertNotIn("ODOO_VERSION", env_map)
        self.assertEqual(runtime_source["artifact_odoo_version"], "")

    def test_a_provider_only_odoo_version_without_an_artifact_version_is_refused(self) -> None:
        with self.assertRaises(OdooTargetReplacementStageError) as refusal:
            self._apply(
                declare_odoo_version=False,
                manifest_odoo_version="",
                site_values={},
                provider_odoo_version="18.0",
            )

        self.assertEqual(refusal.exception.code, "plan_not_ready.provider_keys_unrecorded")
        self.assertEqual(refusal.exception.detail_keys, ("ODOO_VERSION",))

    def test_artifact_odoo_version_wins_over_the_site_setting(self) -> None:
        env_map, runtime_source = self._apply(
            declare_odoo_version=True,
            manifest_odoo_version="19.0",
            site_values={"ODOO_VERSION": "18.0"},
        )

        self.assertEqual(env_map["ODOO_VERSION"], "19.0")
        self.assertEqual(runtime_source["artifact_odoo_version"], "19.0")

    def test_manifest_without_odoo_version_keeps_the_site_setting(self) -> None:
        env_map, runtime_source = self._apply(
            declare_odoo_version=True,
            manifest_odoo_version="",
            site_values={"ODOO_VERSION": "18.0"},
        )

        self.assertEqual(env_map["ODOO_VERSION"], "18.0")
        self.assertEqual(runtime_source["artifact_odoo_version"], "")

    def test_artifact_odoo_version_does_not_reach_a_lane_that_does_not_declare_it(self) -> None:
        env_map, runtime_source = self._apply(
            declare_odoo_version=False,
            manifest_odoo_version="19.0",
            site_values={},
        )

        self.assertNotIn("ODOO_VERSION", env_map)
        self.assertEqual(runtime_source["artifact_odoo_version"], "")


class OdooStableTargetReplacementSiteEnvironmentTests(unittest.TestCase):
    """Replacement delivers the site's own environment, resolved from real records."""

    def _apply(
        self,
        *,
        write_records: Callable[[PostgresRecordStore], None],
        policy_rules: tuple[RuntimeSecretSafetyRule, ...],
    ) -> tuple[OdooStableTargetReplacementApplyResult, str, Mock]:
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
        )
        store.runtime_key_safety_policy_records = (
            RuntimeKeySafetyPolicyRecord(
                record_id="runtime-key-safety-policy-test",
                status="active",
                source="test",
                updated_at="2026-05-05T22:45:00Z",
                rules=policy_rules,
            ),
        )
        persisted_env = "\n".join(
            (
                *_DATABASE_ENV_LINES,
                "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                "ODOO_DB_VOLUME=cm_testing_odoo_db",
            )
        )

        def _fetch_target_payload(**_: object) -> JsonValue:
            return {
                "name": "cm-testing",
                "sourceType": "raw",
                "composePath": "docker-compose.yml",
                "composeFile": "services: {}",
                "env": persisted_env,
            }

        def _update_env(*, env_text: str, **_: object) -> None:
            nonlocal persisted_env
            persisted_env = env_text

        with TemporaryDirectory() as temporary_directory_name:
            control_plane_root = Path(temporary_directory_name)
            database_url = f"sqlite+pysqlite:///{control_plane_root / 'launchplane.sqlite3'}"
            with patch.dict(
                os.environ,
                {
                    control_plane_secrets.LAUNCHPLANE_SECRET_MASTER_KEY_ENV_VAR: "test-master-key",
                    "LAUNCHPLANE_DATABASE_URL": database_url,
                },
                clear=True,
            ):
                record_store = PostgresRecordStore(database_url=database_url)
                record_store.ensure_schema()
                for record in store.runtime_environment_records:
                    record_store.write_runtime_environment_record(record)
                write_records(record_store)
                # The plan and key safety read the same records the resolver delivers.
                store.runtime_environment_records = record_store.list_runtime_environment_records()
                store.secret_records = record_store.list_secret_records()
                store.secret_bindings = record_store.list_secret_bindings()
                record_store.close()
                with (
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                        return_value=("host", "token"),
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                        side_effect=_fetch_target_payload,
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                        return_value={"deploymentId": "deploy-123", "status": "success"},
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
                    ) as sync_source,
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.ensure_compose_web_domain_route"
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.fetch_dokploy_converted_compose_file",
                        return_value=control_plane_dokploy.render_odoo_raw_compose_file(
                            hold_web_until_integration_readback=False,
                            image_reference="ghcr.io/cbusillo/odoo-tenant-cm@sha256:artifact",
                            domain_hosts=("cm-testing.shinycomputers.com",),
                            runtime_port=8069,
                        ),
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.update_dokploy_target_env",
                        side_effect=_update_env,
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.trigger_deployment"
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.wait_for_target_deployment"
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.execute_odoo_post_deploy",
                        return_value=OdooPostDeployResult(
                            context="cm",
                            instance="testing",
                            phase="deploy",
                            post_deploy_status="pass",
                        ),
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.verify_odoo_stable_readiness",
                        return_value=_verification_result(),
                    ),
                    patch(
                        "control_plane.workflows.odoo_stable_target_replacement.wait_for_runtime_identity_healthcheck_with_retry",
                        side_effect=_matching_runtime_identity_healthcheck,
                    ),
                ):
                    result = execute_odoo_stable_target_replacement_apply(
                        control_plane_root=control_plane_root,
                        record_store=store,
                        request=OdooStableTargetReplacementApplyRequest(
                            product="odoo-tenant-cm", instance="testing"
                        ),
                        dokploy_request=cast(DokployRequest, _request),
                    )
        return result, persisted_env, sync_source

    def test_compose_refuses_unsupported_inputs_before_provider_writes(self) -> None:
        for value in ("fixture\x00value",):
            with self.subTest(value=value):

                def write_records(record_store: PostgresRecordStore) -> None:
                    record_store.write_runtime_environment_record(
                        RuntimeEnvironmentRecord(
                            scope="context",
                            context="cm",
                            env={"APP_SETTING": value},
                            updated_at="2026-07-25T00:00:00Z",
                        )
                    )

                result, persisted_env, sync_source = self._apply(
                    write_records=write_records,
                    policy_rules=(
                        RuntimeSecretSafetyRule(
                            binding_key="ODOO_DB_PASSWORD",
                            secret_class="testing",
                            allowed_contexts=("cm",),
                            allowed_instances=("testing",),
                        ),
                    ),
                )
                self.assertEqual(result.deploy_status, "fail")
                self.assertEqual(result.error_code, "deploy_blocked.unportable_values")
                self.assertEqual(result.error_detail_keys, ("APP_SETTING",))
                self.assertNotIn(value, result.error_message)
                self.assertNotIn("APP_SETTING", persisted_env)
                sync_source.assert_not_called()

    def test_compose_delivers_multiline_and_padded_runtime_values(self) -> None:
        for value in ("fixture\nsecond line", "fixture ", '"literal" $NAME'):
            with self.subTest(value=value):

                def write_records(record_store: PostgresRecordStore) -> None:
                    record_store.write_runtime_environment_record(
                        RuntimeEnvironmentRecord(
                            scope="context",
                            context="cm",
                            env={"APP_SETTING": value},
                            updated_at="2026-07-25T00:00:00Z",
                        )
                    )

                result, persisted_env, _ = self._apply(
                    write_records=write_records,
                    policy_rules=(
                        RuntimeSecretSafetyRule(
                            binding_key="ODOO_DB_PASSWORD",
                            secret_class="testing",
                            allowed_contexts=("cm",),
                            allowed_instances=("testing",),
                        ),
                    ),
                )
                self.assertEqual(result.deploy_status, "pass")
                self.assertEqual(
                    control_plane_dokploy.parse_dokploy_env_text(persisted_env)["APP_SETTING"],
                    value,
                )

    def test_plan_lists_the_keys_it_would_deliver_without_requiring_declarations(self) -> None:
        store = _Store(
            target_record=_target_record(),
            target_id_record=_target_id_record(),
            inventory=_inventory(),
        )
        store.runtime_environment_records = (
            *store.runtime_environment_records,
            RuntimeEnvironmentRecord(
                scope="context",
                context="cm",
                env={"ODOO_LIMIT_TIME_REAL": "600"},
                updated_at="2026-07-25T00:00:00Z",
                source_label="test",
            ),
            RuntimeEnvironmentRecord(
                scope="global",
                env={"EVERY_PRODUCT_SETTING": "global"},
                updated_at="2026-07-25T00:00:00Z",
                source_label="test",
            ),
        )
        with (
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("host", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "name": "cm-testing",
                    "env": "\n".join(
                        (
                            *_DATABASE_ENV_LINES,
                            "ODOO_DATA_VOLUME=cm_testing_odoo_data",
                            "ODOO_LOG_VOLUME=cm_testing_odoo_logs",
                            "ODOO_DB_VOLUME=cm_testing_odoo_db",
                        )
                    ),
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "deploy-123", "status": "success"},
            ),
        ):
            plan = build_odoo_stable_target_replacement_plan(
                control_plane_root=Path("."),
                record_store=store,
                request=OdooStableTargetReplacementRequest(
                    product="odoo-tenant-cm", instance="testing"
                ),
                dokploy_request=cast(DokployRequest, _request),
            )

        self.assertEqual(plan.plan_status, "ready")
        self.assertIn("ODOO_LIMIT_TIME_REAL", plan.delivered_runtime_keys)
        self.assertIn("ODOO_DB_NAME", plan.delivered_runtime_keys)
        self.assertNotIn("EVERY_PRODUCT_SETTING", plan.delivered_runtime_keys)
        self.assertNotIn("600", plan.model_dump_json())

    def test_testing_lane_gets_undeclared_site_settings_but_never_a_worker_key(self) -> None:
        def write_records(record_store: PostgresRecordStore) -> None:
            record_store.write_runtime_environment_record(
                RuntimeEnvironmentRecord(
                    scope="context",
                    context="cm",
                    env={"ODOO_LIMIT_TIME_REAL": "600"},
                    updated_at="2026-07-25T00:00:00Z",
                    source_label="test",
                )
            )
            for scope, integration, key in (
                ("context", "runtime_environment", "CM_DATA_PASSWORD"),
                ("context", "launchplane_worker", "PRODUCTION_BACKUP_SSH_KNOWN_HOSTS"),
                ("context_instance", "launchplane_worker", "PRODUCTION_BACKUP_SSH_PRIVATE_KEY"),
            ):
                control_plane_secrets.write_secret_value(
                    record_store=record_store,
                    scope=scope,  # type: ignore[arg-type]
                    integration=integration,
                    name=key.lower(),
                    plaintext_value=f"{key.lower()}-value",
                    binding_key=key,
                    context_name="cm",
                    instance_name="testing" if scope == "context_instance" else "",
                    actor="test",
                )

        result, persisted_env, _sync_source = self._apply(
            write_records=write_records,
            policy_rules=(
                RuntimeSecretSafetyRule(
                    binding_key="CM_DATA_PASSWORD",
                    secret_class="testing",
                    allowed_contexts=("cm",),
                    allowed_instances=("testing",),
                ),
            ),
        )

        self.assertEqual(result.deploy_status, "pass")
        env_map = control_plane_dokploy.parse_dokploy_env_text(persisted_env)
        # Neither key is declared on the profile; both are the site's own.
        self.assertEqual(env_map["ODOO_LIMIT_TIME_REAL"], "600")
        self.assertEqual(env_map["CM_DATA_PASSWORD"], "cm_data_password-value")
        self.assertNotIn("PRODUCTION_BACKUP_SSH_", persisted_env)
        self.assertNotIn("production_backup_ssh", persisted_env)

    def test_a_lane_retirement_keeps_a_site_setting_off_that_lane(self) -> None:
        def write_records(record_store: PostgresRecordStore) -> None:
            record_store.write_runtime_environment_record(
                RuntimeEnvironmentRecord(
                    scope="context",
                    context="cm",
                    env={"ENV_OVERRIDE_CONFIG_PARAM__FISHBOWL__HOST": "fishbowl.example"},
                    updated_at="2026-07-25T00:00:00Z",
                    source_label="test",
                )
            )
            (instance_record,) = (
                record
                for record in record_store.list_runtime_environment_records()
                if record.scope == "instance"
            )
            record_store.write_runtime_environment_record(
                instance_record.model_copy(
                    update={
                        "schema_version": 2,
                        "retired_provider_keys": ("ENV_OVERRIDE_CONFIG_PARAM__FISHBOWL__HOST",),
                    }
                )
            )

        result, persisted_env, _sync_source = self._apply(
            write_records=write_records,
            policy_rules=(
                RuntimeSecretSafetyRule(
                    binding_key="ODOO_DB_PASSWORD",
                    secret_class="testing",
                    allowed_contexts=("cm",),
                    allowed_instances=("testing",),
                ),
            ),
        )

        self.assertEqual(result.deploy_status, "pass")
        self.assertNotIn("FISHBOWL", persisted_env)

    def test_testing_lane_refuses_a_site_shared_production_integration_secret_before_writes(
        self,
    ) -> None:
        def write_records(record_store: PostgresRecordStore) -> None:
            control_plane_secrets.write_secret_value(
                record_store=record_store,
                scope="context",
                integration="runtime_environment",
                name="shopify_api_token",
                plaintext_value="production-shopify-token",
                binding_key="SHOPIFY_API_TOKEN",
                context_name="cm",
                actor="test",
            )

        for policy_rules in (
            # Classified as production: never allowed on testing.
            (
                RuntimeSecretSafetyRule(
                    binding_key="SHOPIFY_API_TOKEN",
                    secret_class="prod_only",
                    allowed_contexts=("cm",),
                ),
            ),
            # Never classified: refused rather than carried.
            (
                RuntimeSecretSafetyRule(
                    binding_key="ODOO_DB_PASSWORD",
                    secret_class="testing",
                    allowed_contexts=("cm",),
                    allowed_instances=("testing",),
                ),
            ),
        ):
            with self.subTest(rule=policy_rules[0].binding_key):
                result, persisted_env, sync_source = self._apply(
                    write_records=write_records, policy_rules=policy_rules
                )

                self.assertEqual(result.deploy_status, "fail")
                self.assertIn("SHOPIFY_API_TOKEN", result.error_message)
                self.assertNotIn("production-shopify-token", result.error_message)
                self.assertNotIn("SHOPIFY_API_TOKEN", persisted_env)
                sync_source.assert_not_called()


class OdooTargetReplacementFailureStageTests(unittest.TestCase):
    @staticmethod
    def _raise_in_stage(error: click.ClickException) -> None:
        with _failure_stage("post_deploy_setup_failed"):
            raise error

    def test_failure_stage_codes_an_uncoded_error_and_keeps_a_coded_one(self) -> None:
        with self.assertRaises(OdooTargetReplacementStageError) as raised:
            self._raise_in_stage(
                click.ClickException("Odoo post-deploy target cm/testing is missing.")
            )
        self.assertEqual(raised.exception.code, "post_deploy_setup_failed")
        self.assertEqual(_unexpected_error_code(raised.exception), "post_deploy_setup_failed")

        denial = DurableOperationAuthorizationDeniedError(
            code="operation_authorization_revoked", message="revoked"
        )
        with self.assertRaises(DurableOperationAuthorizationDeniedError) as kept:
            self._raise_in_stage(denial)
        self.assertIs(kept.exception, denial)

    def test_stage_error_keeps_long_env_key_names_and_drops_anything_else(self) -> None:
        long_key = "ODOO_OVERRIDE_SECRET__CONFIG_PARAM__REPAIRSHOPR__SYNC_DB__PASSWORD"
        longest_key = "K" * 128
        error = OdooTargetReplacementStageError(
            "deploy_blocked.runtime_key_safety_refused",
            "Runtime key-safety gate failed for live target sync.",
            (long_key, longest_key, "K" * 129, "lower_case", "HOST=db.example.com", ""),
        )

        self.assertEqual(error.detail_keys, tuple(sorted((long_key, longest_key))))
        # The deploy step's recorded failure keeps them too.
        failure = _deploy_step_failure(error)
        self.assertEqual(failure.code, "deploy_blocked.runtime_key_safety_refused")
        self.assertEqual(failure.keys, tuple(sorted((long_key, longest_key))))

    def test_every_deploy_check_has_a_description_and_fits_the_error_code(self) -> None:
        for check in DEPLOY_BLOCKED_DESCRIPTIONS:
            code = deploy_blocked_code(check)
            self.assertRegex(code, r"^[a-z0-9][a-z0-9_.-]{0,63}$")
            self.assertEqual(safe_operation_error_code(code), code)
            self.assertTrue(deploy_failure_description(code))

    def test_runtime_errors_map_to_deploy_checks(self) -> None:
        self.assertEqual(
            deploy_blocked_code_for_runtime_error("runtime_key_safety_failed"),
            "deploy_blocked.runtime_key_safety_refused",
        )
        self.assertEqual(
            deploy_blocked_code_for_runtime_error("some_future_runtime_error"),
            "deploy_blocked.runtime_settings_unavailable",
        )

    def test_deploy_step_failure_keeps_codes_and_never_the_message(self) -> None:
        uncoded = _deploy_step_failure(click.ClickException("Provider 203.0.113.42 refused."))
        coded = _deploy_step_failure(
            OdooTargetReplacementStageError(
                deploy_blocked_code("unportable_values"),
                "Value of ODOO_KEY on db.internal is multiline.",
                ("ODOO_KEY", "not a key"),
            )
        )

        self.assertEqual(
            (uncoded.code, uncoded.description, uncoded.keys),
            ("deploy_failed", "The deploy step failed.", ()),
        )
        self.assertEqual(coded.code, "deploy_blocked.unportable_values")
        self.assertEqual(coded.keys, ("ODOO_KEY",))
        for failure in (uncoded, coded):
            self.assertNotIn("203.0.113.42", failure.model_dump_json())
            self.assertNotIn("db.internal", failure.model_dump_json())

    def test_every_plan_blocker_code_has_a_description_and_fits_the_error_code(self) -> None:
        for code in ODOO_TARGET_REPLACEMENT_PLAN_BLOCKER_CODES:
            self.assertIn(code, PLAN_BLOCKER_DESCRIPTIONS)
            self.assertRegex(f"plan_not_ready.{code}", r"^[a-z0-9][a-z0-9_.-]{0,63}$")


if __name__ == "__main__":
    unittest.main()
