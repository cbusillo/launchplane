"""Prepare an independent private recipient without publishing or starting it."""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, cast

import yaml

from control_plane import runtime_environments
from control_plane.integration_allowances import canonical_sha256
from control_plane.contracts.production_recipient import (
    ProductionRecipientPlan,
    RecipientWriterReference,
    ProductionRecipientRecord,
    ProductionRecipientRequest,
)
from control_plane.contracts.runtime_identity import COMPOSE_IMAGE_REFERENCE_ENV_KEYS
from control_plane.dokploy import api, compose, source
from control_plane.dokploy.network_capacity import (
    BridgeNetworkCapacityRefused,
    compose_bridge_network_requirement,
    require_bridge_network_capacity,
)
from control_plane.dokploy.native_copy_stream import NativeSourceAuthorizationDenied
from control_plane.generic_web_deploy_http import (
    GenericWebDeployProductMismatchError,
    resolve_generic_web_deploy_lane,
)
from control_plane.http_error_evidence import log_handled_error_cause
from control_plane.production_recipient_resources import inspect_resources
from control_plane.production_recipient_upstreams import (
    require_delivered_upstreams,
    upstream_connections,
    upstream_binding,
)
from control_plane.provider_operations import (
    ProviderMutationOutcome,
    ProviderMutationRejectedError,
    ProviderMutationUnknownError,
    ProviderObservation,
    ProviderOperationLease,
    provider_operation_response_payload,
)
from control_plane.runtime_platform_credentials import looks_like_credential
from control_plane.storage.postgres import PostgresRecordStore
from control_plane.testing_activation import read_product_compose, verified_product_image
from control_plane.testing_activation_compose import (
    environment_mapping,
    interpolate,
    qualify_compose,
)
from control_plane.workflows.ship import utc_now_timestamp

ROUTE = "/v1/products/{product}/production-recipient"


def provider_binding_digest(payload: dict[str, Any]) -> str:
    """Pin configuration and placement, excluding deployment/status observations."""
    return canonical_sha256(
        {
            key: payload.get(key)
            for key in (
                "composeId",
                "appName",
                "serverId",
                "environmentId",
                "composeFile",
                "sourceType",
                "composeType",
                "env",
                "domains",
                "mounts",
                "serviceNetworks",
                "autoDeploy",
                "customGitUrl",
                "customGitBranch",
                "composePath",
            )
        }
    )


def custody(
    store: PostgresRecordStore, product: str, context: str
) -> ProductionRecipientRecord | None:
    payload = store.read_production_recipient(product, context)
    return ProductionRecipientRecord.model_validate(payload) if payload else None


class RecipientAuthorityChanged(ValueError):
    """Successful authority or provider comparisons proved the review outdated."""


class RecipientSourceNotMaterialized(ValueError):
    pass


def require_readable_provider_payload(payload: dict[str, Any], *, prepared: bool = False) -> None:
    """A partial/error object cannot establish a changed provider projection.

    Dokploy's optional fields keep their existing omitted/null semantics. The
    retained target may use another source mode; its source is not parsed as the
    prepared recipient's JSON Compose document.
    """
    if any(
        not isinstance(payload.get(key), str) or not payload[key]
        for key in ("composeId", "appName")
    ):
        raise ValueError("Provider recipient identity is unavailable.")
    for key in (
        "serverId",
        "environmentId",
        "composeFile",
        "sourceType",
        "composeType",
        "env",
        "customGitUrl",
        "customGitBranch",
        "composePath",
    ):
        if payload.get(key) is not None and not isinstance(payload[key], str):
            raise ValueError("Provider recipient text is unreadable.")
    for key in ("autoDeploy", "randomize", "isolatedDeployment"):
        if payload.get(key) is not None and not isinstance(payload[key], bool):
            raise ValueError("Provider recipient settings are unreadable.")
    for key in ("domains", "mounts", "serviceNetworks"):
        if payload.get(key) is not None and not isinstance(payload[key], (list, dict)):
            raise ValueError("Provider recipient isolation inventory is unreadable.")
    if prepared and (
        any(
            not isinstance(payload.get(key), str) or not payload[key]
            for key in ("environmentId", "sourceType")
        )
        or not isinstance(payload.get("autoDeploy"), bool)
    ):
        raise ValueError("Prepared provider configuration is incomplete.")


def readable_provider_compose(document: Any) -> dict[str, Any]:
    """Validate observation shape before comparing source or converted output."""
    if (
        not isinstance(document, dict)
        or not isinstance(document.get("services"), dict)
        or not document["services"]
        or any(not isinstance(service, dict) for service in document["services"].values())
        or not isinstance(document.get("volumes", {}), dict)
    ):
        raise ValueError("Provider Compose observation is unreadable.")
    return document


def read_provider_compose(raw: str) -> dict[str, Any]:
    """Preserve JSON source semantics and accept Dokploy's YAML observations."""
    try:
        document = json.loads(raw)
    except json.JSONDecodeError:
        try:
            document = yaml.safe_load(raw)
        except yaml.YAMLError as error:
            raise ValueError("Provider Compose observation is unreadable.") from error
    return readable_provider_compose(document)


def authority_snapshot(store: PostgresRecordStore, product: str, context: str) -> dict[str, Any]:
    from control_plane.product_config_service import (
        ProductConfigOwnershipMismatchError,
        resolve_product_config_profile,
    )

    try:
        resolve_product_config_profile(store, product=product, context=context, instance="prod")
        profile, lane = resolve_generic_web_deploy_lane(
            record_store=store, product=product, instance="prod"
        )
    except (ProductConfigOwnershipMismatchError, GenericWebDeployProductMismatchError) as error:
        raise RecipientAuthorityChanged("Production lane ownership or driver changed.") from error
    if (
        lane.context != context
        or not profile.is_active
        or profile.public_website != "none"
        or lane.generic_web_extensions.configured
    ):
        raise RecipientAuthorityChanged(
            "A private, active generic-web production lane is required."
        )
    target = store.read_dokploy_target_record(context_name=context, instance_name="prod")
    target_id = store.read_dokploy_target_id_record(context_name=context, instance_name="prod")
    provider = store.read_provider_target_record(context_name=context, instance_name="prod")
    if (
        target.target_type != "compose"
        or provider.provider_id != "dokploy"
        or provider.target_category != "compose"
        or provider.target_id != target_id.target_id
        or target.public_hosts
        or target.pending_public_host_effects
    ):
        raise RecipientAuthorityChanged(
            "Exact Compose authority without public traffic is required."
        )
    if any(
        row.target_id == target_id.target_id and (row.context, row.instance) != (context, "prod")
        for rows in (store.list_provider_target_records(), store.list_dokploy_target_id_records())
        for row in rows
    ):
        raise RecipientAuthorityChanged("Another lane shares this production target.")
    bindings = store.list_secret_bindings()
    # Include inherited bindings and their version metadata; never resolved values.
    selected_bindings = [
        row for row in bindings if row.context in {"", context} and row.instance in {"", "prod"}
    ]
    policies = store.list_production_backup_policy_records(
        product=product, context_name=context, instance_name="prod"
    )
    target_ids = {key for row in policies for key in row.target_ids}
    runtime = [
        row
        for row in store.list_runtime_environment_records()
        if (row.scope == "global" or row.context == context) and row.instance in {"", "prod"}
    ]
    try:
        inventory = store.read_environment_inventory(
            context_name=context, instance_name="prod"
        ).model_dump(mode="json")
    except FileNotFoundError:
        inventory = None
    return {
        "profile": profile.model_dump(mode="json"),
        "target": target.model_dump(mode="json"),
        "target_id": target_id.model_dump(mode="json"),
        "provider": provider.model_dump(mode="json"),
        "inventory": inventory,
        "runtime": [row.model_dump(mode="json") for row in runtime],
        "bindings": [row.model_dump(mode="json") for row in selected_bindings],
        "secrets": [
            store.read_secret_record(key).model_dump(mode="json")
            for key in sorted({row.secret_id for row in selected_bindings})
        ],
        "backup_policies": [row.model_dump(mode="json") for row in policies],
        "backup_targets": [
            row.model_dump(mode="json")
            for row in store.list_production_backup_target_records()
            if row.target_id in target_ids
        ],
        "health_endpoints": [
            row.model_dump(mode="json")
            for row in store.list_private_health_endpoint_records(
                product=product, context_name=context, instance_name="prod"
            )
        ],
    }


def authority_identity(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Binding timestamps are bookkeeping; identity, version and all owned revisions stay exact."""
    result = dict(snapshot)
    result["bindings"] = [
        {key: value for key, value in row.items() if key not in {"created_at", "updated_at"}}
        for row in snapshot.get("bindings", [])
    ]
    return result


def same_recipient_authority(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
    return authority_identity(actual) == authority_identity(expected)


def runtime_values(
    store: PostgresRecordStore,
    root: Path,
    record: ProductionRecipientRecord,
    *,
    published: bool = False,
) -> dict[str, str]:
    if published and (
        record.phase not in {"published", "retiring_old", "old_retired"} or not record.publication
    ):
        raise ValueError("Published rendering requires a current recorded publication.")
    environment = runtime_environments.resolve_site_runtime_environment(
        control_plane_root=root,
        context_name=record.context,
        instance_name="prod",
        database_url=store.database_url,
        target_environment_override={},
    )
    keys = {*record.request.volume_keys.values(), *record.request.ports}
    if keys & (environment.secret_keys | environment.retired_keys) or not keys <= set(
        environment.values
    ):
        raise ValueError("Use existing, nonsecret, unretired production resource settings.")
    values = dict(environment.values)
    require_delivered_upstreams(store, record)
    for role, key in record.request.volume_keys.items():
        values[key] = record.volumes[role]
    for key, value in record.request.ports.items():
        if not published and (
            values.get(key) == str(value) or record.retained_target.env.get(key) == str(value)
        ):
            raise ValueError("Candidate ports must differ from production ports.")
        values[key] = str(value)
    values.update(dict.fromkeys(COMPOSE_IMAGE_REFERENCE_ENV_KEYS, record.image_reference))
    if any(
        looks_like_credential(key, value) and key not in environment.secret_keys
        for key, value in values.items()
    ):
        raise ValueError("Credentials require existing managed production bindings.")
    return values


def qualified_render(record: ProductionRecipientRecord, values: dict[str, str]) -> dict[str, Any]:
    try:
        return _qualified_render(record, values)
    except (KeyError, TypeError, AttributeError, OverflowError) as error:
        raise ValueError("Malformed production Compose source is not qualified.") from error


def _qualified_render(record: ProductionRecipientRecord, values: dict[str, str]) -> dict[str, Any]:
    document = interpolate(json.loads(record.compose_source), values)
    if not isinstance(document, dict):
        raise ValueError("Compose source is unavailable.")
    services = document.get("services", {})
    if set(services) != {record.request.application_service, record.request.database_service}:
        raise ValueError("Fresh-state preparation supports one application and one database.")
    import re

    if (
        re.fullmatch(
            r"[A-Za-z0-9./:_-]+@sha256:[a-f0-9]{64}",
            str(services[record.request.database_service].get("image", "")),
        )
        is None
    ):
        raise ValueError(
            "The database verifier requires an immutable database image in product source."
        )
    # Runtime limits are product-owned source, not a service-host override. The
    # actual converted provider definition must agree with this exact source.
    for name, service in services.items():
        required = record.request.service_limits[name]
        deploy = service.get("deploy", {})
        limits = deploy.get("resources", {}).get("limits", {})
        if (
            set(deploy) != {"resources"}
            or set(deploy["resources"]) != {"limits"}
            or set(limits) != {"cpus", "memory"}
        ):
            raise ValueError("Each service must declare only explicit CPU and memory limits.")
        if (
            not 0 < float(limits["cpus"]) <= required.cpus
            or not 0 < memory_bytes(str(limits["memory"])) <= required.memory_bytes
        ):
            raise ValueError("Product source exceeds its reviewed service resource limits.")
        import shlex

        command = service.get("command", [])
        arguments = shlex.split(command) if isinstance(command, str) else command
        if not isinstance(arguments, list) or any(
            not isinstance(argument, str) for argument in arguments
        ):
            raise ValueError("Command arguments must be explicit strings.")

        def normalized_option(argument: object) -> str:
            option = str(argument).split("=", 1)[0].replace("_", "-")
            while option.startswith(("--loose-", "--maximum-")):
                option = "--" + option.split("-", 3)[3]
            return option

        if name == record.request.database_service and (
            "entrypoint" in service
            or any(normalized_option(argument).startswith("--defaults-") for argument in arguments)
        ):
            raise ValueError(
                "The database must use its image entrypoint and explicit reviewed command limits."
            )
        if name == record.request.database_service and required.command_memory_limits:
            index = int(bool(arguments and arguments[0] in {"mariadbd", "mysqld"}))
            while index < len(arguments):
                argument = arguments[index]
                if not argument.startswith("--") or argument == "--":
                    raise ValueError(
                        "Database memory bounds require direct database options, not a wrapper."
                    )
                index += (
                    2
                    if "=" not in argument
                    and normalized_option(argument) in required.command_memory_limits
                    else 1
                )
        for argument_name, maximum in required.command_memory_limits.items():
            configured = [
                (
                    str(argument).split("=", 1)[1]
                    if "=" in str(argument)
                    else str(arguments[index + 1])
                    if index + 1 < len(arguments)
                    else ""
                )
                for index, argument in enumerate(arguments)
                if normalized_option(argument) == argument_name
            ]
            if len(configured) != 1 or not 0 < memory_bytes(configured[0]) <= maximum:
                raise ValueError("Product source must enforce its reviewed command memory limit.")
    qualified = deepcopy(document)
    upstream_connections(record, document, values)
    for upstream in record.request.upstreams:
        environment = environment_mapping(
            qualified["services"][upstream.service].get("environment", {})
        )
        qualified["services"][upstream.service]["environment"] = environment
        for key in upstream.keys.values():
            environment.pop(key, None)
    for service in qualified["services"].values():
        service.pop("deploy")
        environment = environment_mapping(service.get("environment", {}))
        service["environment"] = environment
        from urllib.parse import urlsplit

        for key, value in tuple(environment.items()):
            if key.endswith("_URL") and isinstance(value, str):
                parsed = urlsplit(value)
                if parsed.hostname in {*services, "localhost", "127.0.0.1", "::1"}:
                    environment.pop(key)
    qualify_compose(
        qualified,
        volumes=set(record.volumes.values()),
        ports=set(record.request.ports.values()),
        credential_values={
            value for key, value in values.items() if looks_like_credential(key, value)
        },
    )
    if services[record.request.application_service]["image"] != record.image_reference:
        raise ValueError("The application must use its verified product artifact.")
    return cast(dict[str, Any], document)


def memory_bytes(value: str) -> int:
    import re

    match = re.fullmatch(r"([0-9]+)([kmgt]?)(?:i?b)?", value.strip(), re.IGNORECASE)
    if not match:
        raise ValueError("A bounded explicit memory size is required.")
    exponent = "kmgt".index(match[2].lower()) + 1 if match[2] else 0
    return int(int(match[1]) * (1024**exponent))


def custody_reservation_ids(record: ProductionRecipientRecord) -> list[str]:
    """Reservation IDs this custody recorded for its writers and its execution."""
    return (
        [entry["record_id"] for entry in record.writer_custody if entry.get("record_id")]
        + [
            value["record_id"]
            for key, value in record.execution.items()
            if key.startswith("reservation:")
        ]
        + (
            [record.execution["original_reservation"]["record_id"]]
            if record.execution.get("original_reservation")
            else []
        )
    )


def unsettled_publication_operation(
    session: Any, record: ProductionRecipientRecord, original_key: str
) -> bool:
    """Any running or uncertain operation of this custody, its recipient or its old target."""
    from sqlalchemy import or_, select

    from control_plane.storage.postgres import LaunchplaneIdempotencyRow
    from control_plane.workflows.generic_web_deploy_provider import (
        generic_web_provider_target_key,
    )

    keys = ["production-recipient:" + record.product + ":" + record.context] + [
        generic_web_provider_target_key(
            provider_id="dokploy",
            context=record.context,
            instance="prod",
            target_type="compose",
            target_id=target_id,
        )
        for target_id in (record.target_id, record.retained_target_id.target_id)
        if target_id
    ]
    rows = session.scalars(
        select(LaunchplaneIdempotencyRow)
        .where(
            or_(
                LaunchplaneIdempotencyRow.provider_target_key.in_(keys),
                LaunchplaneIdempotencyRow.record_id.in_(custody_reservation_ids(record)),
            ),
            LaunchplaneIdempotencyRow.state != "completed",
        )
        .with_for_update()
    ).all()
    route = ROUTE.format(product=record.product)
    return any((row.route_path, row.idempotency_key) != (route, original_key) for row in rows)


def require_retired_publication(
    store: PostgresRecordStore,
    record: ProductionRecipientRecord,
    host: str,
    token: str,
    original_key: str,
) -> None:
    """A finished publication whose old Compose is gone has nothing left to recover."""
    from control_plane.client_release import native_release_recipient

    if record.phase != "published" or not record.publication:
        raise ValueError("Retain custody with any possible provider effect under its original key.")
    if native_release_recipient(store, store.read_product_profile_record(record.product)):
        raise ValueError("The publishing release still owns this custody.")
    resumed = {
        entry["request"].get("pause_operation_id")
        for entry in record.writer_custody
        if entry["request"]["action"] == "resume"
    }
    if any(
        entry["request"]["action"] == "pause"
        and not entry.get("fenced")
        and entry.get("record_id") not in resumed
        for entry in record.writer_custody
    ):
        raise ValueError("A writer this custody paused has not been resumed.")
    if store.publication_operation_unsettled(record, original_key):
        raise ValueError("An operation of the published custody is still unsettled.")
    try:
        api.fetch_dokploy_target_payload(
            host=host,
            token=token,
            target_type="compose",
            target_id=record.retained_target_id.target_id,
        )
    except api.DokployRequestFailed as error:
        if error.status_code == 404:
            return
        raise
    raise ValueError("The published custody's old placement still exists.")


def build_recipient(
    root: Path,
    store: PostgresRecordStore,
    product: str,
    request: ProductionRecipientRequest,
    actor: str,
    scope: str,
    original_key: str = "",
    *,
    retained_supersession: bool = False,
) -> ProductionRecipientRecord:
    existing = custody(store, product, request.context)
    intent = request.model_copy(update={"mode": "dry-run", "reviewed_plan_sha256": ""})
    if existing and (existing.actor, existing.scope) != (actor, scope):
        raise ValueError("Retain the original production-recipient caller.")
    snapshot = authority_snapshot(store, product, request.context)
    from control_plane.contracts.dokploy_target_record import DokployTargetRecord
    from control_plane.contracts.dokploy_target_id_record import DokployTargetIdRecord
    from control_plane.contracts.deploy_target import ProviderTargetRecord

    target = DokployTargetRecord.model_validate(snapshot["target"])
    target_id = DokployTargetIdRecord.model_validate(snapshot["target_id"])
    host, token = source.read_dokploy_config(control_plane_root=root)
    old = api.fetch_dokploy_target_payload(
        host=host, token=token, target_type="compose", target_id=target_id.target_id
    )
    if old.get("composeId") != target_id.target_id:
        raise ValueError("The provider returned a different production recipient.")
    if existing and not retained_supersession:
        if (
            existing.request == intent
            and same_recipient_authority(existing.authority_snapshot, snapshot)
            and existing.retained_provider_sha256 == provider_binding_digest(old)
        ):
            if original_key and original_key != existing.original_key:
                raise ValueError("Retain the original production-recipient key.")
            return existing
        reservation = store.read_idempotency_record(
            scope=existing.scope,
            route_path=ROUTE.format(product=product),
            idempotency_key=existing.original_key,
        )
        effects = (
            any(
                (
                    existing.project_id,
                    existing.environment_id,
                    existing.target_id,
                    existing.qualified_at,
                )
            )
            or reservation is not None
        )
        if original_key == existing.original_key or (effects and existing.phase != "published"):
            raise ValueError(
                "Retain custody with any possible provider effect under its original key."
            )
        if effects:
            require_retired_publication(store, existing, host, token, original_key)
    plan_digest = canonical_sha256(
        {
            "product": product,
            "request": intent.model_dump(mode="json"),
            "authority": snapshot,
            "provider_sha256": provider_binding_digest(old),
            **({"predecessor": existing.plan_sha256} if retained_supersession and existing else {}),
        }
    )
    record = ProductionRecipientRecord(
        product=product,
        context=request.context,
        actor=actor,
        scope=scope,
        original_key=original_key,
        execution_fence_version=1,
        writer_custody=existing.writer_custody if existing and retained_supersession else [],
        request=intent,
        plan_sha256="",
        namespace="lp-prod-recipient-" + plan_digest[:32],
        retained_target=target,
        retained_target_id=target_id,
        retained_provider=ProviderTargetRecord.model_validate(snapshot["provider"]),
        authority_snapshot=snapshot,
        retained_provider_sha256=provider_binding_digest(old),
        compose_source=read_product_compose(
            store,
            product,
            request.source_commit,
            target.compose_path or str(old.get("composePath") or ""),
        ),
        image_reference=verified_product_image(store, product, request.source_commit),
        supersedes_plan_sha256=existing.plan_sha256 if existing else "",
        prior_attempts=(
            [*existing.prior_attempts, existing.model_dump(mode="json", exclude={"prior_attempts"})]
            if existing
            else []
        ),
    )
    values = runtime_values(store, root, record)
    qualified_render(record, values)
    # The key owns execution, but is not part of the saved dry-run's digest.
    record.plan_sha256 = canonical_sha256(
        record.model_dump(exclude={"plan_sha256", "original_key"})
    )
    return record


def plan(record: ProductionRecipientRecord) -> dict[str, Any]:
    return ProductionRecipientPlan(
        writer_operations=tuple(
            RecipientWriterReference(
                operation_id=entry["record_id"],
                binding_id=entry["request"]["binding_id"],
                preparation_plan_sha256=entry["request"]["preparation_plan_sha256"],
                action=entry["request"]["action"],
            )
            for entry in record.writer_custody
        ),
        product=record.product,
        context=record.context,
        plan_sha256=record.plan_sha256,
        publication_sha256=str(record.publication.get("published_sha256") or ""),
        source_commit=record.request.source_commit,
        image_reference=record.image_reference,
        retained_binding_sha256=canonical_sha256(
            {
                "target": record.retained_target.model_dump(mode="json"),
                "target_id": record.retained_target_id.model_dump(mode="json"),
                "provider": record.retained_provider.model_dump(mode="json"),
            }
        ),
        qualified=bool(record.qualified_at),
        qualified_at=record.qualified_at,
        upstream_qualified=bool(record.upstream_proof),
        recovery_qualified=bool(record.recovery_proof),
        custody_sha256=canonical_sha256(record.model_dump(mode="json")),
        phase=record.phase,
    ).model_dump(mode="json")


@dataclass
class ProductionRecipientAdapter:
    root: Path
    store: PostgresRecordStore
    product: str
    request: ProductionRecipientRequest
    actor: str
    scope: str
    trace_id: str
    original_key: str = ""

    def target_key(self) -> str:
        return "production-recipient:" + self.product + ":" + self.request.context

    def reconciliation_key(self) -> str:
        return self.request.reviewed_plan_sha256

    def execution_key(self) -> str:
        record = custody(self.store, self.product, self.request.context)
        if record and record.continuation:
            if self.original_key != record.original_key:
                if record.phase == "published":
                    # A later move; current() refuses it unless the publication is retired.
                    return self.original_key
                raise ValueError("Retain the original preparation key.")
            return self.original_key + ":continuation:" + record.plan_sha256
        return self.original_key

    def current(self) -> ProductionRecipientRecord:
        return build_recipient(
            self.root,
            self.store,
            self.product,
            self.request,
            self.actor,
            self.scope,
            self.original_key,
        )

    def require_unchanged(self, record: ProductionRecipientRecord) -> None:
        if not same_recipient_authority(
            authority_snapshot(self.store, self.product, record.context), record.authority_snapshot
        ):
            raise RecipientAuthorityChanged("Production authority changed after review.")
        if record.phase in {"retiring_old", "old_retired"} and record.execution.get(
            "retirement_started_at"
        ):
            return
        host, token = source.read_dokploy_config(control_plane_root=self.root)
        old = api.fetch_dokploy_target_payload(
            host=host,
            token=token,
            target_type="compose",
            target_id=record.retained_target_id.target_id,
        )
        require_readable_provider_payload(old)
        if provider_binding_digest(old) != record.retained_provider_sha256:
            # An identity-only response is not a readable changed configuration.
            # This is minimum readability, not a new provider schema: legacy
            # retained sources need not declare sourceType or use JSON Compose.
            if not isinstance(old.get("composeFile"), str) and not old.get("sourceType"):
                raise ValueError("Retained provider configuration is incomplete.")
            raise RecipientAuthorityChanged(
                "The retained production recipient changed after review."
            )

    def save(self, record: ProductionRecipientRecord, **updates: Any) -> ProductionRecipientRecord:
        replacement = record.model_copy(update=updates)
        self.store.write_production_recipient(
            expected=record.model_dump(mode="json"), replacement=replacement.model_dump(mode="json")
        )
        return replacement

    def verify_configuration(
        self, record: ProductionRecipientRecord, *, published: bool = False
    ) -> tuple[dict[str, Any], dict[str, str]]:
        self.require_unchanged(record)
        host, token = source.read_dokploy_config(control_plane_root=self.root)
        payload = api.fetch_dokploy_target_payload(
            host=host, token=token, target_type="compose", target_id=record.target_id
        )
        require_readable_provider_payload(payload, prepared=True)
        expected = readable_provider_compose(json.loads(record.compose_source))
        for volume in expected["volumes"].values():
            volume["external"] = True
        if (
            payload.get("composeId") != record.target_id
            or payload.get("environmentId") != record.environment_id
            or payload.get("appName") != record.app_name
            or str(payload.get("serverId") or "") != record.request.destination_server_id
            or payload.get("sourceType") != "raw"
            or payload.get("autoDeploy") is not False
            or any(
                payload.get(field)
                for field in (
                    "domains",
                    "mounts",
                    "serviceNetworks",
                    "randomize",
                    "isolatedDeployment",
                )
            )
        ):
            raise RecipientAuthorityChanged(
                "Recipient identity, isolation or configuration changed."
            )
        if read_provider_compose(str(payload.get("composeFile") or "null")) != expected:
            raise RecipientAuthorityChanged(
                "The provider source differs from the reviewed immutable source."
            )
        values = runtime_values(self.store, self.root, record, published=published)
        actual_environment = api.parse_dokploy_env_text(str(payload.get("env") or ""))
        unstarted_values = {
            key: value
            for key, value in values.items()
            if key not in COMPOSE_IMAGE_REFERENCE_ENV_KEYS or key in actual_environment
        }
        allowed_environments = [unstarted_values]
        if record.execution.get("runtime_identity"):
            from control_plane.contracts.runtime_identity import (
                RuntimeIdentity,
                runtime_identity_env,
            )

            deployed_values = {
                **values,
                **runtime_identity_env(
                    RuntimeIdentity.model_validate(record.execution["runtime_identity"])
                ),
            }
            allowed_environments = (
                [unstarted_values] if not record.execution.get("trigger_requested_at") else []
            ) + [deployed_values]
        if actual_environment not in allowed_environments:
            raise RecipientAuthorityChanged(
                "The provider environment differs from managed production inputs."
            )
        qualified_render(record, values)
        return expected, values

    def verify(self, record: ProductionRecipientRecord, *, published: bool = False) -> None:
        expected, values = self.verify_configuration(record, published=published)
        host, token = source.read_dokploy_config(control_plane_root=self.root)
        converted = compose.fetch_dokploy_converted_compose_file(
            host=host, token=token, compose_id=record.target_id
        )
        if converted.strip() == "null":
            raise RecipientSourceNotMaterialized("The recipient source is not materialized.")
        actual = read_provider_compose(converted)
        actual.pop("name", None)
        for name, service in actual.get("services", {}).items():
            labels = service.pop("labels", {})
            if isinstance(labels, list):
                labels = dict(label.split("=", 1) for label in labels)
            if not isinstance(labels, dict) or any(
                not isinstance(key, str) or not isinstance(value, str)
                for key, value in labels.items()
            ):
                raise ValueError("Provider labels are unreadable.")
            allowed = {
                "dokploy.organization.id",
                "dokploy.project.id",
                "dokploy.project",
                "dokploy.environment.id",
                "dokploy.environment",
                "dokploy.application.id",
                "dokploy.application",
                "dokploy.service",
            }
            if set(labels) - allowed or (
                labels
                and (
                    labels.get("dokploy.application.id") != record.target_id
                    or labels.get("dokploy.service") != name
                )
            ):
                raise RecipientAuthorityChanged(
                    "Provider-added labels are not private recipient metadata."
                )
        actual = interpolate(actual, values)
        expected = interpolate(expected, values)
        if not expected.get("networks") and all(
            "networks" not in service for service in actual["services"].values()
        ):
            compose.discard_unused_dokploy_network(actual, expected=expected)
        if actual != expected:
            raise RecipientAuthorityChanged(
                "The actual provider render differs from reviewed source and limits."
            )

    def unused_recipient(self, record: ProductionRecipientRecord) -> dict[str, Any]:
        host, token = source.read_dokploy_config(control_plane_root=self.root)
        payload = api.fetch_dokploy_target_payload(
            host=host, token=token, target_type="compose", target_id=record.target_id
        )
        if (
            payload.get("composeId") != record.target_id
            or payload.get("environmentId") != record.environment_id
            or str(payload.get("serverId") or "") != record.request.destination_server_id
            or any(
                payload.get(key)
                for key in (
                    "domains",
                    "mounts",
                    "serviceNetworks",
                    "randomize",
                    "isolatedDeployment",
                )
            )
            or api.list_deployments_for_target(
                host=host, token=token, target_type="compose", target_id=record.target_id
            )
        ):
            raise ValueError("Retain a recipient with unqualified identity or deployment effects.")
        return cast(dict[str, Any], payload)

    def recover_placement(
        self,
        record: ProductionRecipientRecord,
        *,
        persist: bool = True,
        guard: Callable[[], None] | None = None,
    ) -> ProductionRecipientRecord:
        """Adopt only observed IDs in this original namespace; never repeat an unknown create."""

        def advance(
            current: ProductionRecipientRecord, **updates: Any
        ) -> ProductionRecipientRecord:
            if not persist:
                return current.model_copy(update=updates)
            if guard is None:
                raise ValueError("Placement adoption requires the current execution lease.")
            guard()
            return self.save(current, **updates)

        if record.phase == "prepared":
            return record
        host, token = source.read_dokploy_config(control_plane_root=self.root)
        matches = [
            item
            for item in api.fetch_dokploy_projects(host=host, token=token)
            if item.get("name") == record.namespace
        ]
        if len(matches) != 1:
            raise ValueError("Original placement is absent or ambiguous; retain its original key.")
        project = cast(dict[str, Any], matches[0])
        project_id = project.get("projectId")
        if (
            not isinstance(project_id, str)
            or not project_id
            or (record.project_id and record.project_id != project_id)
        ):
            raise ValueError("Original project identity changed.")
        if not record.project_id:
            if record.phase != "create_project":
                raise ValueError("Unrequested project placement.")
            record = advance(record, project_id=project_id, phase="project_ready")
        environments = project.get("environments")
        if not isinstance(environments, list) or not all(
            isinstance(item, dict) for item in environments
        ):
            raise ValueError("Original environment inventory is incomplete.")
        candidates = [item for item in environments if item.get("name") == record.namespace]
        if not candidates and record.phase == "project_ready":
            return record
        if len(candidates) != 1:
            raise ValueError("Original environment is absent or ambiguous.")
        environment = candidates[0]
        environment_id = environment.get("environmentId")
        if (
            not isinstance(environment_id, str)
            or not environment_id
            or (record.environment_id and record.environment_id != environment_id)
        ):
            raise ValueError("Original environment identity changed.")
        if not record.environment_id:
            if record.phase != "create_environment":
                raise ValueError("Unrequested environment placement.")
            record = advance(record, environment_id=environment_id, phase="environment_ready")
        recipients = environment.get("compose")
        if not isinstance(recipients, list) or not all(
            isinstance(item, dict) for item in recipients
        ):
            raise ValueError("Original recipient inventory is incomplete.")
        candidates = [item for item in recipients if item.get("name") == record.namespace]
        if not candidates and record.phase == "environment_ready":
            return record
        if len(candidates) != 1:
            raise ValueError("Original recipient is absent or ambiguous.")
        target_id = candidates[0].get("composeId")
        if (
            not isinstance(target_id, str)
            or not target_id
            or (record.target_id and record.target_id != target_id)
        ):
            raise ValueError("Original recipient identity changed.")
        if not record.target_id:
            if record.phase != "create_recipient":
                raise ValueError("Unrequested recipient placement.")
            record = advance(record, target_id=target_id, phase="recipient_ready")
        self.unused_recipient(record)
        return record

    def observe(
        self, provider_operation_key: str, provider_effect_phase: str, reconciliation_key: str
    ) -> ProviderObservation:
        try:
            record = custody(self.store, self.product, self.request.context)
            if record is None:
                return ProviderObservation("absent", retry_safe=True)
            if (
                record.plan_sha256 != reconciliation_key
                or record.scope != self.scope
                or record.original_key != self.original_key
            ):
                return ProviderObservation("unknown")
            self.require_unchanged(record)
            record = self.recover_placement(record, persist=False)
            if not record.target_id or record.phase == "recipient_ready":
                return ProviderObservation("absent", retry_safe=True)
            try:
                self.verify(record)
            except ValueError as error:
                log_handled_error_cause(error, self.trace_id)
                unused = self.unused_recipient(record)
                if (
                    record.before_configuration_sha256
                    and provider_binding_digest(unused) == record.before_configuration_sha256
                ):
                    return ProviderObservation("absent", retry_safe=True)
                if not isinstance(error, RecipientSourceNotMaterialized):
                    return ProviderObservation("unknown")
                self.verify_configuration(record)
                return ProviderObservation("absent", retry_safe=True)
            if not record.qualified_at:
                return ProviderObservation("absent", retry_safe=True)
            return ProviderObservation(
                "present",
                response_payload=provider_operation_response_payload(
                    trace_id=self.trace_id, records={}, result=plan(record)
                ),
            )
        except Exception as error:
            log_handled_error_cause(error, self.trace_id)
            return ProviderObservation("unknown")

    def apply(
        self, provider_operation_key: str, lease: ProviderOperationLease
    ) -> ProviderMutationOutcome:
        # A reacquired reservation clears its current-attempt checkpoint. It
        # does not erase the original attempt's possible provider effects.
        started = True
        try:
            existing = custody(self.store, self.product, self.request.context)
            reservation = self.store.read_idempotency_record(
                scope=self.scope,
                route_path=ROUTE.format(product=self.product),
                idempotency_key=self.execution_key(),
            )
            started = bool(
                reservation is None
                or reservation.attempt > 1
                or reservation.provider_effect_started_at
                or (
                    existing
                    and any((existing.project_id, existing.environment_id, existing.target_id))
                    # A later move's refusal is pre-effect; those IDs belong to the publication.
                    and not (
                        existing.phase == "published" and existing.original_key != self.original_key
                    )
                )
            )
            record = self.current()
            if record.plan_sha256 != self.request.reviewed_plan_sha256:
                raise ValueError("Review the current production recipient plan.")
            existing = custody(self.store, self.product, record.context)
            superseding = existing is not None and record.plan_sha256 != existing.plan_sha256
            if existing is not None and not superseding:
                if (
                    reservation is None
                    or reservation.state != "running"
                    or reservation.provider_effect_started_at
                    or record.qualified_at
                ):
                    raise ValueError("Reconcile the original checkpoint before continuation.")
                if reservation.attempt > 1:
                    record = self.recover_placement(record, guard=lease.assert_current)

            def checkpoint(phase: str) -> None:
                nonlocal started
                lease.assert_current()
                self.require_unchanged(record)
                lease.checkpoint_effect(phase)
                started = True

            self.require_unchanged(record)
            lease.assert_current()
            host, token = source.read_dokploy_config(control_plane_root=self.root)
            if existing is None or superseding:
                if any(
                    row.get("name") == record.namespace
                    for row in api.fetch_dokploy_projects(host=host, token=token)
                ):
                    raise ValueError("A preparation namespace already exists without custody.")
                require_bridge_network_capacity(
                    host=host,
                    token=token,
                    server_id=record.request.destination_server_id,
                    required_networks=compose_bridge_network_requirement(
                        json.loads(record.compose_source)
                    ),
                )
                self.store.write_production_recipient(
                    expected=existing.model_dump(mode="json") if existing else None,
                    replacement=record.model_dump(mode="json"),
                    # current() admitted it only after proving the publication retired.
                    retired_publication=existing is not None and existing.phase == "published",
                )
            for phase, path, field, body in (
                (
                    "create_project",
                    "/api/project.create",
                    "projectId",
                    {
                        "name": record.namespace,
                        "description": "Private production replacement; serving binding preserved",
                    },
                ),
                ("create_environment", "/api/environment.create", "environmentId", {}),
                ("create_recipient", "/api/compose.create", "composeId", {}),
            ):
                storage_field = {
                    "projectId": "project_id",
                    "environmentId": "environment_id",
                    "composeId": "target_id",
                }[field]
                if getattr(record, storage_field):
                    continue
                if field == "environmentId":
                    body = {"name": record.namespace, "projectId": record.project_id}
                if field == "composeId":
                    from control_plane.production_recipient_retirement_names import (
                        require_unretired_provider_name,
                    )

                    require_unretired_provider_name(self.store, record.namespace)
                    body = {
                        "name": record.namespace,
                        "appName": record.namespace,
                        "environmentId": record.environment_id,
                        "serverId": record.request.destination_server_id,
                        "composeType": "docker-compose",
                    }
                record = self.save(record, phase=phase)
                checkpoint(phase)
                from control_plane.production_recipient_retirement_names import provider_name_guard

                with provider_name_guard(
                    self.store, record.namespace if field == "composeId" else ""
                ):
                    result = api.dokploy_request(
                        host=host,
                        token=token,
                        path=path,
                        method="POST",
                        payload=cast(api.JsonObject, body),
                    )
                if (
                    field == "projectId"
                    and isinstance(result, dict)
                    and isinstance(result.get("project"), dict)
                ):
                    result = result["project"]
                if (
                    not isinstance(result, dict)
                    or not isinstance(result.get(field), str)
                    or not result[field]
                ):
                    raise ValueError("Creation outcome is unknown; retain the original key.")
                record = self.save(
                    record,
                    **{
                        storage_field: result[field],
                        "phase": {
                            "projectId": "project_ready",
                            "environmentId": "environment_ready",
                            "composeId": "recipient_ready",
                        }[field],
                    },
                )
            fresh = self.unused_recipient(record)
            import re

            app_name = fresh.get("appName")
            if (
                not isinstance(app_name, str)
                or not re.fullmatch(re.escape(record.namespace) + r"(?:-[a-z0-9]{6})?", app_name)
                or fresh.get("domains")
            ):
                raise ValueError("Fresh recipient identity is unverified.")
            configured = False
            if record.before_configuration_sha256:
                if provider_binding_digest(fresh) != record.before_configuration_sha256:
                    self.verify_configuration(record)
                    configured = True
            else:
                if fresh.get("env"):
                    raise ValueError("The fresh recipient has an unexpected environment.")
                record = self.save(
                    record,
                    app_name=app_name,
                    before_configuration_sha256=provider_binding_digest(fresh),
                )
            inspect_resources(
                self.root, record, prepare=not configured, materialize=True, checkpoint=checkpoint
            )
            if record.request.upstreams:
                from control_plane.production_recipient_host import (
                    run_recipient_program,
                    upstream_program,
                )

                values = runtime_values(self.store, self.root, record)
                rendered = qualified_render(record, values)
                binding = upstream_binding(record)
                evidence = run_recipient_program(
                    self.root,
                    record,
                    {
                        "connections": upstream_connections(record, rendered, values),
                        "image": rendered["services"][record.request.database_service]["image"],
                        "binding": binding,
                        "project": record.app_name,
                    },
                    upstream_program(),
                    checkpoint,
                    scrub_guard=lambda: lease.checkpoint_effect("scrub_upstream_probe"),
                )
                if (
                    evidence.get("recipient_upstreams_ok") != "true"
                    or evidence.get("recipient_upstreams_binding") != binding
                ):
                    raise ValueError("The actual destination upstream grants are not read-only.")
                if not record.upstream_proof:
                    record = self.save(
                        record,
                        upstream_proof={
                            "binding": binding,
                            "observed_at": utc_now_timestamp(),
                            "grants": "read_only",
                            "origin": "recipient_default_network",
                        },
                    )
            template = json.loads(record.compose_source)
            for volume in template["volumes"].values():
                volume["external"] = True
            if not configured:
                env_text = api.serialize_dokploy_env_text(
                    runtime_values(self.store, self.root, record), target_type="compose"
                )
                record = self.save(record, phase="configure_recipient")
                checkpoint(record.phase)
                api.dokploy_request(
                    host=host,
                    token=token,
                    path="/api/compose.update",
                    method="POST",
                    payload={
                        "composeId": record.target_id,
                        "sourceType": "raw",
                        "composePath": "docker-compose.yml",
                        "composeFile": json.dumps(template),
                        "autoDeploy": False,
                        "env": env_text,
                    },
                )
            self.verify(record)
            inspect_resources(self.root, record, prepare=False, checkpoint=checkpoint)
            lease.assert_current()
            record = self.save(record, qualified_at=utc_now_timestamp(), phase="qualified")
            self.require_unchanged(record)
            return ProviderMutationOutcome(
                202,
                provider_operation_response_payload(
                    trace_id=self.trace_id, records={}, result=plan(record)
                ),
            )
        except Exception as error:
            log_handled_error_cause(error, self.trace_id)
            if not started:
                raise ProviderMutationRejectedError(
                    error
                    if isinstance(
                        error, (BridgeNetworkCapacityRefused, NativeSourceAuthorizationDenied)
                    )
                    else ValueError("Production preparation refused before provider effects.")
                ) from error
            raise ProviderMutationUnknownError(
                "Keep the original key and both recipients; outcome requires reconciliation."
            ) from error
