from __future__ import annotations

from control_plane.contracts.lane_service_restart import SERVICE_RESTART_ROUTE
from control_plane.contracts.retained_volume_sweep import RETAINED_VOLUME_SWEEP_ROUTE
from control_plane.contracts.testing_candidate_release import TESTING_CANDIDATE_RELEASE_ROUTE
from control_plane.contracts.integration_attestation import INTEGRATION_ATTESTATION_ROUTE
from control_plane.contracts.release_request import RELEASE_REQUEST_ROUTE
from control_plane.testing_retry import TESTING_RETRY_ROUTE
from control_plane.client_release_backup_continuation import BACKUP_CONTINUATION_ROUTE
from control_plane.http_routes.discussion_topics import ROUTE as DISCUSSION_TOPICS_ROUTE
from control_plane.private_testing_transport import ROUTE as PRIVATE_TESTING_TRANSPORT_ROUTE
from control_plane.private_testing_activation import ROUTE as PRIVATE_TESTING_ACTIVATION_ROUTE
from control_plane.contracts.odoo_walkthrough import WALKTHROUGH_ROUTE
from control_plane.contracts.disposable_lane import (
    DISPOSABLE_LANE_OBSERVATION_ROUTE,
    TESTING_REPLACEMENT_RESOURCES_ROUTE,
    TESTING_REPLACEMENT_BOOTSTRAP_ROUTE,
    TESTING_PUBLIC_INGRESS_ROUTE,
    TESTING_PRIVATE_INGRESS_ROUTE,
    TESTING_VERIFICATION_ROUTE,
)
from control_plane.merge_train_policy_operations import MERGE_TRAIN_OPERATIONAL_POLICY_ROUTE
from control_plane.testing_generation_retirement import ROUTE as TESTING_GENERATION_RETIREMENT_ROUTE
from control_plane.testing_address import ROUTE as TESTING_ADDRESS_ROUTE
from control_plane.odoo_production_reset import ROUTE as ODOO_PRODUCTION_RESET_ROUTE
from control_plane.testing_lane_aliases import ROUTE as TESTING_LANE_ALIASES_ROUTE
from control_plane.generic_web_deploy_recovery_http import (
    GENERIC_WEB_DEPLOY_RECOVERY_DRY_RUN_ROUTE,
    GENERIC_WEB_DEPLOY_RECOVERY_APPLY_ROUTE,
)

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.routing import APIRoute

from control_plane.openapi_export import (
    build_deterministic_export_app,
    canonical_openapi_document,
)
from control_plane.legacy_preview_reconciliation import LEGACY_PREVIEW_RECONCILIATION_ROUTE
from control_plane.odoo_website_settings import ODOO_WEBSITE_SETTINGS_ROUTE
from control_plane.contracts.record_fields import SHA256_PATTERN


SCHEMA_VERSION = 1
NORMALIZATION_VERSION = 1
_REPOSITORY_ROOT = Path(__file__).resolve().parent.parent

_SCHEMA_KEYS = frozenset(
    {
        "additionalProperties",
        "allOf",
        "anyOf",
        "const",
        "default",
        "deprecated",
        "enum",
        "exclusiveMaximum",
        "exclusiveMinimum",
        "format",
        "items",
        "maxItems",
        "maxLength",
        "maxProperties",
        "maximum",
        "minItems",
        "minLength",
        "minProperties",
        "minimum",
        "multipleOf",
        "oneOf",
        "pattern",
        "properties",
        "required",
        "type",
        "uniqueItems",
        "x-launchplane-safe-output",
    }
)
_SEMANTICALLY_UNORDERED_LIST_KEYS = frozenset({"enum", "required"})
_SOURCE_SHA_PATTERN = re.compile(r"^(unknown|[0-9a-f]{40}|[0-9a-f]{64})$")
_UNSAFE_STRING_PATTERNS = (
    re.compile(r"https?://", re.IGNORECASE),
    re.compile(r"\bLAUNCHPLANE_[A-Z0-9_]+\b"),
    re.compile(r"\b(?:token|password|private[_-]?key)\s*[:=]", re.IGNORECASE),
)


class AgentOperatorContractError(ValueError):
    pass


@dataclass(frozen=True)
class OperationSpec:
    method: str
    path: str
    purpose: str
    supported_surfaces: tuple[str, ...]
    modes: tuple[str, ...]
    idempotency: str
    reviewed_evidence: tuple[str, ...]


OPERATION_SPECS = (
    OperationSpec(
        "POST",
        "/v1/drivers/odoo/post-deploy",
        "Configure native website indexing only when website_indexing is present, using recorded production_use, exact runtime/route binding and reviewed native baseline. Other requests retain normal post-deploy maintenance behavior.",
        ("service_api",),
        ("dry-run", "apply", "readback"),
        "apply",
        ("website_indexing.reviewed_plan",),
    ),
    OperationSpec(
        "POST",
        "/v1/product-onboarding/apply",
        "Review advanced manifests without effects using product read scope; protected apply retains its existing authority and accepts a current-record-bound reviewed digest.",
        ("service_api",),
        ("dry_run", "apply"),
        "optional",
        ("reviewed_plan_sha256",),
    ),
    OperationSpec(
        "POST",
        "/v1/drivers/odoo/app-maintenance",
        "Run stable post-deploy maintenance; preview fixtures support dry-run/apply/readback, and fixed parts import supports dry-run/apply with original-key recovery. Preview apply binds reviewed_plan_sha256.",
        ("agent_helper", "service_api"),
        ("dry-run", "apply", "readback"),
        "apply",
        ("reviewed_plan_sha256",),
    ),
    OperationSpec(
        "GET",
        "/v1/products/{product}/testing-rebuild/{operation_id}/migrated-source",
        "Read the original migrated testing pair upload state without publishing bytes or changing a receipt.",
        ("service_api",),
        ("read",),
        "none",
        (),
    ),
    OperationSpec(
        "GET",
        "/v1/products/{product}/preview-evidence",
        "Read exact original evidence, or opt into bounded current container observations without broad qualification, provider history, publication or effects.",
        ("service_api",),
        ("read",),
        "none",
        (),
    ),
    OperationSpec(
        "POST",
        "/v1/product-profiles/{product}/generic-web-transition",
        "Review shared-web declarations; Director agents may apply preview-only changes on an existing generic-web product, preserving every stable declaration and existing credential gates.",
        ("service_api", "browser"),
        ("dry-run", "apply"),
        "apply",
        ("reviewed_plan_sha256",),
    ),
    OperationSpec(
        "GET",
        "/v1/products/{product}/preview-snapshot-version",
        "Read only recorded base-module version from an exact original-bound immutable snapshot without restore or database access.",
        ("service_api",),
        ("read",),
        "none",
        (),
    ),
    OperationSpec(
        "GET",
        "/v1/products/{product}/environments/{environment}/aggregate-counts",
        "Read bounded aggregate counts from a qualified sanitized disposable testing copy with provenance and no data writes.",
        ("service_api",),
        ("read",),
        "none",
        (),
    ),
    OperationSpec(
        "GET",
        "/v1/products/{product}/environments/{environment}/odoo-inventory-readback",
        "Read current stored inventory, bounded private part witnesses and one declared purchaser seed on exact testing without writes or external connections.",
        ("service_api",),
        ("read",),
        "none",
        (),
    ),
    OperationSpec(
        "POST",
        INTEGRATION_ATTESTATION_ROUTE,
        "Record an exact-merge engineering attestation with a confirming independent model review; records no new Client decision and never promotes.",
        ("service_api",),
        ("dry-run", "apply", "readback"),
        "body",
        ("reviewed_evidence_sha256", "review"),
    ),
    OperationSpec(
        "POST",
        RELEASE_REQUEST_ROUTE,
        "Record a Director request or agreed finish-line release decision and deliver its Client invitation without accepting or deploying.",
        ("service_api", "browser"),
        ("request",),
        "body",
        ("checklist_digest", "decision_reference"),
    ),
    OperationSpec(
        "POST",
        BACKUP_CONTINUATION_ROUTE,
        "Review or continue an unused generic-web backup or a proved pre-dispatch Odoo promotion under its original accepted release; retain failed history and unknown-effect fences.",
        ("service_api",),
        ("dry-run", "apply", "readback"),
        "body",
        ("expected_digest",),
    ),
    OperationSpec(
        "GET",
        "/v1/products/{product}/environments/{environment}/discord-identity",
        "Identify an exact testing Discord credential through fixed provider reads without changing origin or qualifying isolation.",
        ("service_api",),
        ("read",),
        "none",
        (),
    ),
    OperationSpec(
        "POST",
        GENERIC_WEB_DEPLOY_RECOVERY_DRY_RUN_ROUTE,
        "Inspect an exact generic-web original without mutation, including completed testing abandonment readback by its retained reference.",
        ("service_api",),
        ("dry-run", "readback"),
        "original",
        (),
    ),
    OperationSpec(
        "POST",
        GENERIC_WEB_DEPLOY_RECOVERY_APPLY_ROUTE,
        "Recover a reviewed original or abandon only a fenced testing verifier, preserving unknown history without provider mutation.",
        ("service_api",),
        ("apply",),
        "original",
        ("expected_recovery_digest",),
    ),
    OperationSpec(
        "GET",
        "/v1/products/{product}/environments/{environment}/shopify-identity",
        "Read hash-only held testing Shopify identity and compare applied production identity without activation or credential output.",
        ("service_api",),
        ("read",),
        "none",
        (),
    ),
    OperationSpec(
        "GET",
        "/v1/products/{product}/environments/{environment}/health-history",
        "Read complete paginated retained health and identity evidence within existing lane read access; no probes or mutations.",
        ("service_api",),
        ("read",),
        "none",
        (),
    ),
    OperationSpec(
        "GET",
        "/v1/monitoring-authority-history",
        "Read settled monitoring revisions and completed batch confirmations within existing product-profile read access; earlier authority stays unknown.",
        ("service_api",),
        ("read",),
        "none",
        (),
    ),
    OperationSpec(
        "GET",
        DISCUSSION_TOPICS_ROUTE,
        "Read a product's discussion topics within existing product-profile read access.",
        ("service_api",),
        ("read",),
        "none",
        (),
    ),
    OperationSpec(
        "PUT",
        DISCUSSION_TOPICS_ROUTE + "/{topic_id}",
        "Add neutral discussion metadata as an admin or Director agent; retries preserve the topic.",
        ("service_api",),
        ("add",),
        "none",
        (),
    ),
    OperationSpec(
        "POST",
        DISCUSSION_TOPICS_ROUTE + "/{topic_id}/close",
        "Close discussion metadata without accepting a release or changing product configuration.",
        ("service_api",),
        ("close",),
        "none",
        (),
    ),
    OperationSpec(
        "GET",
        TESTING_RETRY_ROUTE,
        "Review recovery of an exhausted Odoo testing artifact using read authority; queue no work.",
        ("service_api",),
        ("read",),
        "none",
        (),
    ),
    OperationSpec(
        "POST",
        TESTING_RETRY_ROUTE,
        "Review and re-arm the exhausted attempt budget for the exact verified Odoo testing artifact, retaining existing data and all operation history; the reconciler performs deployment.",
        ("service_api",),
        ("dry-run", "apply"),
        "apply",
        ("reviewed_plan_sha256",),
    ),
    OperationSpec(
        "POST",
        TESTING_PRIVATE_INGRESS_ROUTE,
        "Configure only an application testing lane's registered private hostname at its existing access-controlled edge; use its retained wildcard certificate and original-key recovery without deploying.",
        ("service_api",),
        ("dry-run", "apply", "readback"),
        "apply",
        ("reviewed_plan_sha256",),
    ),
    OperationSpec(
        "POST",
        PRIVATE_TESTING_ACTIVATION_ROUTE,
        "Install or remove exact reviewed private testing Compose source using immutable product provenance and original-operation recovery; deployment and live TLS proof remain separate.",
        ("service_api", "local_cli"),
        ("dry-run", "apply", "readback"),
        "apply",
        ("expected_plan_sha256", "host_review"),
    ),
    OperationSpec(
        "POST",
        TESTING_PUBLIC_INGRESS_ROUTE,
        "Publish a first-use or restored Odoo testing hostname at its recorded edge with an existing covering certificate; preserve runtime, credentials and retained routes.",
        ("service_api",),
        ("dry-run", "apply", "readback"),
        "apply",
        ("reviewed_plan_sha256",),
    ),
    OperationSpec(
        "POST",
        TESTING_VERIFICATION_ROUTE,
        "Verify the installed Odoo testing copy and finish its deployment and inventory publication without another deployment or restore.",
        ("service_api",),
        ("dry-run", "apply", "readback"),
        "apply",
        ("reviewed_plan_sha256",),
    ),
    OperationSpec(
        "POST",
        PRIVATE_TESTING_TRANSPORT_ROUTE,
        "Plan or compare private testing HTTPS and WSS configuration using current target evidence; no activation or transport verification.",
        ("service_api", "local_cli"),
        ("dry-run", "readback"),
        "none",
        ("expected_plan_sha256",),
    ),
    OperationSpec(
        "POST",
        WALKTHROUGH_ROUTE,
        "Provision or revoke a testing-only Odoo task account, or run its browser inside Launchplane; return only redacted receipts and masked screenshots.",
        ("service_api",),
        ("dry-run", "apply"),
        "apply",
        ("reviewed_plan_sha256",),
    ),
    OperationSpec(
        "POST",
        TESTING_ADDRESS_ROUTE,
        "Amend the current native Odoo testing lane's canonical hostname from exact retained custody, preserving its copy, original hostname and operation fences; verify both public runtime identities before publishing canonical metadata. Cancel an unpublished amendment under its original request and key to restore the route preimage.",
        ("service_api",),
        ("dry-run", "apply", "readback"),
        "apply",
        ("reviewed_plan_sha256",),
    ),
    OperationSpec(
        "POST",
        TESTING_LANE_ALIASES_ROUTE,
        "Set the extra host names a native Odoo testing lane serves beside its canonical host; apply publishes the reviewed route on the current copy and records it, and every later deploy keeps it. An empty list removes them.",
        ("service_api", "generic_caller"),
        ("dry-run", "apply"),
        "apply",
        ("reviewed_plan_sha256",),
    ),
    OperationSpec(
        "POST",
        ODOO_PRODUCTION_RESET_ROUTE,
        "Reset a never-live, resettable Odoo production lane to empty so its first accepted release can start: remove its stack and storage, clear its Compose inputs and finished provider history, and retire its records into the reset's receipt. Apply within five minutes of the reviewed dry run, sending its plan_sha256 and observed_at; a later dry run reports empty_proved. Refuses a live, protected or released lane.",
        ("service_api", "generic_caller"),
        ("dry-run", "apply"),
        "apply",
        ("reviewed_plan_sha256", "reviewed_observed_at"),
    ),
    OperationSpec(
        "POST",
        TESTING_GENERATION_RETIREMENT_ROUTE,
        "Retain an incomplete legacy testing generation and its unknown history without releasing the operation; an isolated successor remains separately qualified.",
        ("service_api",),
        ("dry-run", "apply", "readback", "inspect"),
        "apply",
        ("reviewed_plan_sha256",),
    ),
    OperationSpec(
        "POST",
        TESTING_REPLACEMENT_BOOTSTRAP_ROUTE,
        "Bind the exact fresh Odoo testing generation to its independent hostname and sanitized production-copy reconcile path; runtime proof remains separate.",
        ("service_api",),
        ("dry-run", "apply", "readback"),
        "apply",
        ("reviewed_plan_sha256",),
    ),
    OperationSpec(
        "POST",
        TESTING_REPLACEMENT_RESOURCES_ROUTE,
        "Prepare fresh empty Odoo testing resources while preserving the retained target, qualify their actual backing storage or release an unused initial preparation; this never restores data or starts web.",
        ("service_api",),
        ("dry-run", "apply", "readback", "release"),
        "apply",
        ("reviewed_plan_sha256",),
    ),
    OperationSpec(
        "POST",
        DISPOSABLE_LANE_OBSERVATION_ROUTE,
        "Inspect or collect exact-lane service safety evidence, record unknown assertions or prepare a retained testing replacement. Clear requires the reviewed inspection's expected_binding_sha256 and expected_observation_sha256, comparing the exact current report or its absence on the same owned preview or declared testing lane; changed bindings or later reports refuse without deleting evidence. Unavailable facts stay unknown.",
        ("service_api",),
        ("inspect", "collect", "record", "clear", "prepare-rebuild"),
        "none",
        ("expected_binding_sha256", "expected_observation_sha256"),
    ),
    OperationSpec(
        "POST",
        MERGE_TRAIN_OPERATIONAL_POLICY_ROUTE,
        "Update audited merge-train operational settings within existing authority, with a compared policy baseline and a stable source event.",
        ("service_api",),
        ("apply",),
        "body",
        ("expected_record_id", "expected_policy_sha256"),
    ),
    OperationSpec(
        "POST",
        SERVICE_RESTART_ROUTE,
        "Inspect or restart one existing lane service on its current accepted artifact, or reconcile its original receipt without another restart.",
        ("bounded_admin_helper", "operator_ui", "service_api"),
        ("dry-run", "apply", "reconcile"),
        "apply",
        ("reviewed_plan_digest", "current_artifact_identity", "release_lane_exclusion"),
    ),
    OperationSpec(
        "POST",
        RETAINED_VOLUME_SWEEP_ROUTE,
        "Inspect, apply, or read back one reviewed retained-volume retirement sweep without exposing provider bindings.",
        ("service_api",),
        ("dry-run", "apply", "readback"),
        "apply",
        ("reviewed_plan_sha256", "retirement_record_id", "minimum_age_seconds"),
    ),
    OperationSpec(
        "POST",
        TESTING_CANDIDATE_RELEASE_ROUTE,
        "Inspect failed native testing candidates and original-bound physical capacity; release only the reviewed unused resources and read back actual backing space while preserving sources and operation evidence.",
        ("service_api",),
        ("dry-run", "apply", "readback"),
        "apply",
        ("reviewed_plan_sha256", "receiver_operation_id"),
    ),
    OperationSpec(
        "GET",
        "/v1/agent/context",
        "Read public-safe Launchplane context for an agent task.",
        ("agent_helper", "read_only_service"),
        ("read",),
        "none",
        (),
    ),
    OperationSpec(
        "POST",
        "/v1/agent/write-intents/evaluate",
        "Evaluate a bounded agent write intent before mutation.",
        ("agent_helper", "service_api"),
        ("preflight",),
        "optional",
        (),
    ),
    OperationSpec(
        "POST",
        "/v1/product-config/apply",
        "Dry-run or apply reviewed product configuration.",
        ("agent_helper", "operator_ui", "service_api", "generic_caller"),
        ("dry-run", "apply"),
        "apply",
        ("reviewed_dry_run",),
    ),
    OperationSpec(
        "POST",
        "/v1/public-ingress/notification-policies/apply",
        "Dry-run or apply one health-alert notification policy record; a policy ID keeps its original scope.",
        ("service_api", "generic_caller"),
        ("dry-run", "apply"),
        "optional",
        (),
    ),
    OperationSpec(
        "GET",
        "/v1/outbox/inspection",
        "Read pending and failed outbox deliveries and enabled notification policies with destination references, never secret values.",
        ("service_api", "generic_caller"),
        ("read",),
        "none",
        (),
    ),
    OperationSpec(
        "POST",
        ODOO_WEBSITE_SETTINGS_ROUTE,
        "Prepare artifact-bound website intent without changing the Odoo database.",
        ("service_api",),
        ("dry-run", "apply"),
        "apply",
        ("reviewed_plan_digest",),
    ),
    OperationSpec(
        "POST",
        "/v1/product-config/odoo-addon-settings/apply",
        "Dry-run or apply an Odoo lane's Shopify or Authentik SSO addon settings; secrets only as binding references.",
        ("agent_helper", "operator_ui", "service_api", "generic_caller"),
        ("dry-run", "apply"),
        "apply",
        ("reviewed_plan_digest",),
    ),
    OperationSpec(
        "POST",
        "/v1/work-graph/merge-train/controller/run-once",
        "Advance one merge-train controller phase with bounded recovery evidence.",
        ("agent_helper", "operator_ui", "service_api"),
        ("dry-run", "mutate"),
        "mutate",
        (),
    ),
    OperationSpec(
        "POST",
        "/v1/previews/pr-feedback/remediation",
        "Dry-run or apply bounded historical preview-feedback remediation.",
        ("agent_helper", "operator_ui", "service_api"),
        ("dry-run", "apply"),
        "apply",
        ("reviewed_dry_run",),
    ),
    OperationSpec(
        "POST",
        LEGACY_PREVIEW_RECONCILIATION_ROUTE,
        "Inspect, plan or reconcile one provider-absent legacy generic-web or Odoo preview.",
        ("agent_helper", "service_api"),
        ("inspect", "plan", "apply"),
        "plan_and_apply",
        ("reviewed_plan", "expected_plan_digest", "plan_idempotency_key"),
    ),
    OperationSpec(
        "POST",
        "/v1/product-retirement",
        "Plan or apply protected product retirement.",
        ("protected_workflow", "operator_ui", "service_api"),
        ("plan", "apply"),
        "always",
        ("reviewed_plan_digest",),
    ),
    OperationSpec(
        "POST",
        "/v1/detached-application-retirement",
        "Plan or apply detached application retirement with zero authority writes.",
        ("protected_workflow", "operator_ui", "service_api"),
        ("plan", "apply"),
        "always",
        ("reviewed_plan_digest",),
    ),
    OperationSpec(
        "POST",
        "/v1/authz-policies/managed-rule-sets/reconcile",
        "Dry-run or apply managed authorization reconciliation.",
        ("operator_ui", "service_api"),
        ("dry-run", "apply"),
        "apply",
        ("reviewed_plan_digest",),
    ),
    OperationSpec(
        "GET",
        "/v1/product-profiles/{product}",
        "Read the exact current product profile privately, including lane URLs and its revision, under product-scoped read authority.",
        ("service_api", "generic_caller"),
        ("read",),
        "none",
        (),
    ),
    OperationSpec(
        "POST",
        "/v1/product-profiles/stable-lane-repair/apply",
        "Dry-run or apply a bounded stable-lane profile repair or positively qualified unused production URL correction.",
        ("protected_workflow", "operator_ui", "service_api", "generic_caller"),
        ("dry-run", "apply"),
        "apply",
        ("reviewed_plan_digest",),
    ),
    OperationSpec(
        "GET",
        "/v1/governance/projection",
        "Read governance evidence without granting mutation authority.",
        ("read_only_service", "operator_ui"),
        ("read",),
        "none",
        (),
    ),
)

PROTECTED_WORKFLOWS = (
    {
        "workflow_file": ".github/workflows/product-retirement.yml",
        "reusable_workflow_file": ".github/workflows/reusable-product-retirement.yml",
        "route": "/v1/product-retirement",
    },
    {
        "workflow_file": ".github/workflows/detached-application-retirement.yml",
        "reusable_workflow_file": ".github/workflows/reusable-detached-application-retirement.yml",
        "route": "/v1/detached-application-retirement",
    },
    {
        "workflow_file": ".github/workflows/product-onboarding-manifest.yml",
        "reusable_workflow_file": ".github/workflows/reusable-stable-lane-repair.yml",
        "route": "/v1/product-profiles/stable-lane-repair/apply",
    },
)

INVARIANTS = {
    "product_lifecycle": {
        "states": ["active", "retiring", "retired"],
        "transitions": ["active->retiring", "retiring->retired"],
        "active_automation_states": ["active"],
        "retired_previews_enabled": False,
    },
    "detached_retirement": {
        "authority_write_count": 0,
        "completion_requires_candidate_absence": True,
    },
    "stable_deploy_identity": {
        "target_category": "application",
        "artifact_id": "digest_pinned_evidence_and_runtime_identity",
        "deploy_reference": "published_same_repository_immutable_sha_tag",
        "image_reference": "provider_tag_readback",
        "floating_tags_allowed": False,
    },
    "reconciliation": {
        "pre_effect": "retry_only_after_fixing_the_block",
        "effect_unknown": "reconciliation_required_before_reexecution",
        "landing_sha_source": "terminal_controller_result_only",
    },
    "governance": {
        "owner_acceptance_authoritative": True,
        "github_projection_role": "routing_and_status_only",
        "engineering_review_advisory": True,
        "authorization_admission_and_landing_are_independent": True,
        # Only the Director's signed-in session starts one; never an agent or a Client.
        "temporary_hotfix_start": "director_human_session_only",
    },
    "protected_workflow_policy": {
        "dispatch_and_watch_helper": "github_workflow_babysit.py",
        "raw_workflow_dispatch_allowed": False,
    },
}


def _canonical_json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode()).hexdigest()


def _collect_definitions(value: Any, definitions: dict[str, Any]) -> None:
    if not isinstance(value, Mapping):
        return
    nested = value.get("$defs")
    if isinstance(nested, Mapping):
        definitions.update({str(key): item for key, item in nested.items()})


def _resolve_schema(
    schema: Any,
    components: Mapping[str, Any],
    definitions: Mapping[str, Any],
    resolving: tuple[str, ...],
) -> Any:
    if not isinstance(schema, Mapping) or "$ref" not in schema:
        return schema
    reference = schema["$ref"]
    if not isinstance(reference, str):
        raise AgentOperatorContractError("OpenAPI schema reference must be a string")
    if reference.startswith("#/components/schemas/"):
        name = reference.rsplit("/", maxsplit=1)[-1]
        resolution_key = f"component:{name}"
        if resolution_key in resolving:
            return {"type": "object", "recursive_reference": reference}
        if name not in components:
            raise AgentOperatorContractError(f"Missing OpenAPI schema reference: {reference}")
        return _normalize_schema(components[name], components, {}, (*resolving, resolution_key))
    elif reference.startswith("#/$defs/"):
        name = reference.rsplit("/", maxsplit=1)[-1]
        resolution_key = f"definition:{name}"
        if resolution_key in resolving:
            return {"type": "object", "recursive_reference": reference}
        if name not in definitions:
            raise AgentOperatorContractError(f"Missing OpenAPI schema reference: {reference}")
        return _normalize_schema(
            definitions[name],
            components,
            definitions,
            (*resolving, resolution_key),
        )
    else:
        raise AgentOperatorContractError(f"Unsupported OpenAPI schema reference: {reference}")


def _normalize_schema(
    schema: Any,
    components: Mapping[str, Any],
    definitions: Mapping[str, Any],
    resolving: tuple[str, ...] = (),
) -> Any:
    local_definitions = dict(definitions)
    _collect_definitions(schema, local_definitions)
    resolved = _resolve_schema(schema, components, local_definitions, resolving)
    if resolved is not schema:
        siblings = {key: value for key, value in schema.items() if key != "$ref"}
        normalized_siblings = _normalize_schema(
            siblings,
            components,
            local_definitions,
            resolving,
        )
        if not normalized_siblings:
            return resolved
        return {"allOf": sorted([resolved, normalized_siblings], key=_canonical_json)}
    if isinstance(schema, bool):
        return schema
    if not isinstance(schema, Mapping):
        raise AgentOperatorContractError("OpenAPI schema must be an object or boolean")
    normalized: dict[str, Any] = {}
    for key in sorted(_SCHEMA_KEYS & set(schema)):
        value = schema[key]
        if key == "properties":
            if not isinstance(value, Mapping):
                raise AgentOperatorContractError("OpenAPI properties must be an object")
            normalized[key] = {
                str(name): _normalize_schema(item, components, local_definitions, resolving)
                for name, item in sorted(value.items())
            }
        elif key in {"items", "additionalProperties"} and isinstance(value, (Mapping, bool)):
            normalized[key] = _normalize_schema(value, components, local_definitions, resolving)
        elif key in {"anyOf", "oneOf", "allOf"}:
            if not isinstance(value, Sequence) or isinstance(value, str | bytes):
                raise AgentOperatorContractError(f"OpenAPI {key} must be an array")
            normalized_items = [
                _normalize_schema(item, components, local_definitions, resolving) for item in value
            ]
            normalized[key] = sorted(normalized_items, key=_canonical_json)
        elif key in _SEMANTICALLY_UNORDERED_LIST_KEYS:
            if not isinstance(value, Sequence) or isinstance(value, str | bytes):
                raise AgentOperatorContractError(f"OpenAPI {key} must be an array")
            normalized[key] = sorted(deepcopy(list(value)), key=_canonical_json)
        else:
            normalized[key] = deepcopy(value)
    return normalized


def _normalize_content(
    content: Any,
    components: Mapping[str, Any],
    definitions: Mapping[str, Any],
) -> dict[str, Any]:
    if not isinstance(content, Mapping):
        return {}
    return {
        str(media_type): _normalize_schema(payload.get("schema", {}), components, definitions)
        for media_type, payload in sorted(content.items())
        if isinstance(payload, Mapping)
    }


def _normalize_operation(
    operation: Mapping[str, Any],
    components: Mapping[str, Any],
    definitions: Mapping[str, Any],
) -> dict[str, Any]:
    parameters = []
    for parameter in operation.get("parameters", []):
        if not isinstance(parameter, Mapping):
            raise AgentOperatorContractError("OpenAPI parameters must be objects")
        parameters.append(
            {
                "name": str(parameter.get("name", "")),
                "in": str(parameter.get("in", "")),
                "required": bool(parameter.get("required", False)),
                "schema": _normalize_schema(parameter.get("schema", {}), components, definitions),
            }
        )
    parameters.sort(key=lambda item: (item["in"], item["name"]))

    request_body = operation.get("requestBody")
    normalized_request = None
    if isinstance(request_body, Mapping):
        normalized_request = {
            "required": bool(request_body.get("required", False)),
            "content": _normalize_content(request_body.get("content", {}), components, definitions),
        }

    responses = operation.get("responses", {})
    if not isinstance(responses, Mapping):
        raise AgentOperatorContractError("OpenAPI responses must be an object")
    normalized_responses = {
        str(status): _normalize_content(response.get("content", {}), components, definitions)
        for status, response in sorted(responses.items(), key=lambda item: str(item[0]))
        if isinstance(response, Mapping)
    }
    return {
        "parameters": parameters,
        "request_body": normalized_request,
        "responses": normalized_responses,
    }


def _live_routes(app: FastAPI) -> dict[tuple[str, str], APIRoute]:
    allowed = {(spec.method, spec.path) for spec in OPERATION_SPECS}
    routes: dict[tuple[str, str], APIRoute] = {}
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in route.methods or set():
            key = (method.upper(), route.path)
            if key not in allowed:
                continue
            if key in routes:
                raise AgentOperatorContractError(f"Duplicate allow-listed route: {key}")
            routes[key] = route
    missing = sorted(allowed - set(routes))
    if missing:
        raise AgentOperatorContractError(f"Missing allow-listed routes: {missing}")
    return routes


def _dependency_names(route: APIRoute) -> list[str]:
    names = []
    for dependency in route.dependant.dependencies:
        call = dependency.call
        name = getattr(call, "__name__", "") if call is not None else ""
        if name and name != "get_record_store":
            names.append(name)
    return sorted(set(names))


def _source_commit_sha() -> str:
    configured = os.environ.get("GITHUB_SHA")
    if configured:
        return configured
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=_REPOSITORY_ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return completed.stdout.strip() or "unknown"


def _semantic_payload(contract: Mapping[str, Any]) -> dict[str, Any]:
    return {"normalization_version": NORMALIZATION_VERSION, "contract": contract}


def agent_operations(document: Mapping[str, Any], app: FastAPI) -> list[dict[str, Any]]:
    paths = document.get("paths")
    components = document.get("components", {}).get("schemas", {})
    if not isinstance(paths, Mapping) or not isinstance(components, Mapping):
        raise AgentOperatorContractError("Canonical OpenAPI paths or schemas are unavailable")
    routes = _live_routes(app)

    operations = []
    for spec in OPERATION_SPECS:
        path_item = paths.get(spec.path)
        operation = path_item.get(spec.method.lower()) if isinstance(path_item, Mapping) else None
        if not isinstance(operation, Mapping):
            raise AgentOperatorContractError(
                f"Missing allow-listed OpenAPI operation: {spec.method} {spec.path}"
            )
        operation_id = operation.get("operationId")
        if not isinstance(operation_id, str) or not operation_id:
            raise AgentOperatorContractError(f"Missing operation ID: {spec.method} {spec.path}")
        normalized_operation = _normalize_operation(operation, components, {})
        parameter_names = {
            str(parameter.get("name", "")).lower()
            for parameter in operation.get("parameters", [])
            if isinstance(parameter, Mapping)
        }
        has_idempotency_header = "idempotency-key" in parameter_names
        if (spec.idempotency not in {"none", "body"}) != has_idempotency_header:
            raise AgentOperatorContractError(
                f"Idempotency metadata differs from OpenAPI: {spec.method} {spec.path}"
            )
        operations.append(
            {
                "method": spec.method,
                "path": spec.path,
                "operation_id": operation_id,
                "identity_dependencies": _dependency_names(routes[(spec.method, spec.path)]),
                "purpose": spec.purpose,
                "supported_surfaces": list(spec.supported_surfaces),
                "modes": list(spec.modes),
                "idempotency": spec.idempotency,
                "reviewed_evidence": list(spec.reviewed_evidence),
                "response_statuses": sorted(
                    (str(status) for status in operation.get("responses", {})),
                    key=lambda status: (not status.isdigit(), status),
                ),
                "schema_fingerprint_sha256": _digest(normalized_operation),
            }
        )

    _validate_public_safety(operations, "operations")
    return operations


def build_agent_operator_contract(
    *,
    openapi_document: Mapping[str, Any] | None = None,
    app: FastAPI | None = None,
    source_commit_sha: str | None = None,
) -> dict[str, Any]:
    document = openapi_document or canonical_openapi_document()
    operations = agent_operations(document, app or build_deterministic_export_app())

    for workflow in PROTECTED_WORKFLOWS:
        for key in ("workflow_file", "reusable_workflow_file"):
            value = workflow.get(key)
            if value and not (_REPOSITORY_ROOT / value).is_file():
                raise AgentOperatorContractError(f"Missing protected workflow: {value}")

    contract = {
        "operations": operations,
        "protected_workflows": deepcopy(list(PROTECTED_WORKFLOWS)),
        "invariants": deepcopy(INVARIANTS),
    }
    artifact = {
        "schema_version": SCHEMA_VERSION,
        "normalization_version": NORMALIZATION_VERSION,
        "semantic_digest_sha256": _digest(_semantic_payload(contract)),
        "provenance": {"source_commit_sha": source_commit_sha or _source_commit_sha()},
        "contract": contract,
    }
    validate_agent_operator_contract(artifact)
    return artifact


def _assert_exact_keys(value: Mapping[str, Any], expected: set[str], location: str) -> None:
    if set(value) != expected:
        raise AgentOperatorContractError(f"Unexpected {location} keys: {sorted(value)}")


def _validate_public_safety(value: Any, location: str = "artifact") -> None:
    if isinstance(value, str):
        if any(pattern.search(value) for pattern in _UNSAFE_STRING_PATTERNS):
            raise AgentOperatorContractError(f"Unsafe public contract value at {location}")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            _validate_public_safety(str(key), f"{location}.key")
            _validate_public_safety(item, f"{location}.{key}")
        return
    if isinstance(value, list | tuple):
        for index, item in enumerate(value):
            _validate_public_safety(item, f"{location}[{index}]")
        return
    if value is not None and not isinstance(value, bool | int | float):
        raise AgentOperatorContractError(f"Non-JSON contract value at {location}")


def validate_agent_operator_contract(artifact: Mapping[str, Any]) -> None:
    _assert_exact_keys(
        artifact,
        {
            "schema_version",
            "normalization_version",
            "semantic_digest_sha256",
            "provenance",
            "contract",
        },
        "artifact",
    )
    if artifact["schema_version"] != SCHEMA_VERSION:
        raise AgentOperatorContractError("Unsupported schema_version")
    if artifact["normalization_version"] != NORMALIZATION_VERSION:
        raise AgentOperatorContractError("Unsupported normalization_version")
    digest = artifact["semantic_digest_sha256"]
    if not isinstance(digest, str) or not SHA256_PATTERN.fullmatch(digest):
        raise AgentOperatorContractError("Invalid semantic_digest_sha256")
    provenance = artifact["provenance"]
    if not isinstance(provenance, Mapping):
        raise AgentOperatorContractError("Invalid provenance")
    _assert_exact_keys(provenance, {"source_commit_sha"}, "provenance")
    source_sha = provenance["source_commit_sha"]
    if not isinstance(source_sha, str) or not _SOURCE_SHA_PATTERN.fullmatch(source_sha):
        raise AgentOperatorContractError("Invalid provenance source_commit_sha")
    contract = artifact["contract"]
    if not isinstance(contract, Mapping):
        raise AgentOperatorContractError("Invalid contract")
    _assert_exact_keys(contract, {"operations", "protected_workflows", "invariants"}, "contract")

    operations = contract["operations"]
    if not isinstance(operations, list) or len(operations) != len(OPERATION_SPECS):
        raise AgentOperatorContractError("Invalid operation allow-list")
    expected_operations = {(spec.method, spec.path) for spec in OPERATION_SPECS}
    expected_specs = {(spec.method, spec.path): spec for spec in OPERATION_SPECS}
    seen_operations = set()
    operation_keys = {
        "method",
        "path",
        "operation_id",
        "identity_dependencies",
        "purpose",
        "supported_surfaces",
        "modes",
        "idempotency",
        "reviewed_evidence",
        "response_statuses",
        "schema_fingerprint_sha256",
    }
    for operation in operations:
        if not isinstance(operation, Mapping):
            raise AgentOperatorContractError("Invalid operation entry")
        _assert_exact_keys(operation, operation_keys, "operation")
        operation_key = (operation["method"], operation["path"])
        if operation_key not in expected_operations or operation_key in seen_operations:
            raise AgentOperatorContractError("Unexpected or duplicate operation")
        seen_operations.add(operation_key)
        spec = expected_specs[operation_key]
        for field_name in (
            "method",
            "path",
            "operation_id",
            "purpose",
            "idempotency",
        ):
            if not isinstance(operation[field_name], str) or not operation[field_name]:
                raise AgentOperatorContractError(f"Invalid operation {field_name}")
        if operation["purpose"] != spec.purpose:
            raise AgentOperatorContractError("Operation purpose differs from the allow-list")
        if operation["supported_surfaces"] != list(spec.supported_surfaces):
            raise AgentOperatorContractError("Operation surfaces differ from the allow-list")
        if operation["modes"] != list(spec.modes):
            raise AgentOperatorContractError("Operation modes differ from the allow-list")
        if operation["idempotency"] != spec.idempotency:
            raise AgentOperatorContractError("Operation idempotency differs from the allow-list")
        if operation["reviewed_evidence"] != list(spec.reviewed_evidence):
            raise AgentOperatorContractError(
                "Operation reviewed evidence differs from the allow-list"
            )
        for field_name in (
            "identity_dependencies",
            "supported_surfaces",
            "modes",
            "reviewed_evidence",
            "response_statuses",
        ):
            value = operation[field_name]
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise AgentOperatorContractError(f"Invalid operation {field_name}")
        if not operation["identity_dependencies"]:
            raise AgentOperatorContractError("Operation has no identity dependencies")
        fingerprint = operation["schema_fingerprint_sha256"]
        if not isinstance(fingerprint, str) or not SHA256_PATTERN.fullmatch(fingerprint):
            raise AgentOperatorContractError("Invalid operation fingerprint")
    if seen_operations != expected_operations:
        raise AgentOperatorContractError("Operation allow-list is incomplete")

    workflows = contract["protected_workflows"]
    if not isinstance(workflows, list | tuple) or len(workflows) != len(PROTECTED_WORKFLOWS):
        raise AgentOperatorContractError("Invalid protected workflows")
    if workflows != list(PROTECTED_WORKFLOWS):
        raise AgentOperatorContractError("Protected workflows differ from the allow-list")
    invariants = contract["invariants"]
    if not isinstance(invariants, Mapping) or invariants != INVARIANTS:
        raise AgentOperatorContractError("Invalid invariant set")
    expected_digest = _digest(_semantic_payload(contract))
    if digest != expected_digest:
        raise AgentOperatorContractError("Semantic digest does not match contract")
    _validate_public_safety(artifact)


def write_agent_operator_contract(
    output_path: Path,
    *,
    source_commit_sha: str | None = None,
) -> Path:
    artifact = build_agent_operator_contract(source_commit_sha=source_commit_sha)
    if output_path.exists():
        try:
            current = json.loads(output_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            current = None
        current_provenance = current.get("provenance") if isinstance(current, Mapping) else None
        current_source_sha = (
            current_provenance.get("source_commit_sha")
            if isinstance(current_provenance, Mapping)
            else None
        )
        if (
            isinstance(current, Mapping)
            and current.get("semantic_digest_sha256") == artifact["semantic_digest_sha256"]
            and isinstance(current_source_sha, str)
            and current_source_sha != "unknown"
            and _SOURCE_SHA_PATTERN.fullmatch(current_source_sha)
        ):
            artifact["provenance"] = {"source_commit_sha": current_source_sha}
    validate_agent_operator_contract(artifact)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(artifact, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return output_path
