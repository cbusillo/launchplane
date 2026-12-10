from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import inspect
from pathlib import Path
import re
from typing import Any, Literal

import click
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from control_plane.contracts.canonical_json import nonvalidating_compact_sorted_json_sha256
from control_plane.contracts.product_profile_record import LaunchplaneProductProfileRecord
from control_plane.contracts.runtime_environment_record import RuntimeEnvironmentRecord
from control_plane.contracts.retired_production_records import (
    ProductionLaneRecords,
    RetiredProductionRecords,
)
from control_plane.docker_errors import docker_daemon_authorization_denied
from control_plane.runtime_platform_credentials import plain_setting_looks_like_credential
from control_plane.dokploy import api, native_copy_stream, source
from control_plane.generic_web_testing_exclusion import require_quiescent_testing_provider_work
from control_plane.odoo_first_empty_inputs import (
    OriginalLane,
    first_empty_storage_snapshot,
    first_empty_volume_names,
    original_runtime_read_set,
    original_storage_volumes,
    other_lane_volume_names,
    volume_claim_names,
    qualify_first_empty_storage,
    require_no_plaintext_runtime_credentials,
    require_unprotected_original_lane,
)
from control_plane.storage.postgres import DbOnlyMutationRequest, PostgresRecordStore

ROUTE = "/v1/odoo-production-reset"
STORAGE_PROGRAM_TIMEOUT_SECONDS = 300
REVIEW_SECONDS = 300
PROVIDER_FIELDS = frozenset(
    {"composeId", "appName", "serverId", "env", "composeFile", "mounts", "autoDeploy"}
)
PROVIDER_PROJECT_PATTERN = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}"


class OdooProductionResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product: str = Field(min_length=1)
    context: str = Field(min_length=1)
    mode: Literal["dry-run", "apply"] = "dry-run"
    reason: str = Field(min_length=1)
    reviewed_plan_sha256: str = Field(default="", pattern=r"^([a-f0-9]{64})?$")
    reviewed_observed_at: AwareDatetime | None = None


class ResetStorageInventory(BaseModel):
    model_config = ConfigDict(extra="forbid")

    containers: tuple[str, ...] = ()
    volumes: tuple[str, ...] = ()
    volume_created_at: dict[str, str] = Field(default_factory=dict)
    networks: tuple[str, ...] = ()
    project_directory: bool = False
    project_directory_identity: tuple[int, ...] = ()


class OdooProductionResetPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product: str
    context: str
    instance: Literal["prod"] = "prod"
    target_id: str
    retired_record_ids: dict[str, tuple[str, ...]]
    provider_deployment_ids: tuple[str, ...]
    provider_inputs_cleared: bool
    storage: ResetStorageInventory
    observed_at: AwareDatetime
    plan_sha256: str
    applied: bool = False
    empty_proved: bool = False
    first_empty_plan_sha256: str = ""
    absent_production_authority_sha256: str = ""
    retired: RetiredProductionRecords | None = None


@dataclass(frozen=True)
class ProviderState:
    project: str
    server: str
    configuration: dict[str, object]
    inputs_cleared: bool
    deployment_ids: tuple[str, ...]


@dataclass(frozen=True)
class ResetObservation:
    lane: OriginalLane
    volumes: tuple[str, ...]
    foreign_volume_names: tuple[str, ...]
    records: ProductionLaneRecords
    provider: ProviderState
    storage: ResetStorageInventory
    storage_inventory_sha256: str


def never_live_storage_inventory(
    docker: Callable[..., str],
    spec: dict[str, Any],
    *,
    compose_root: Path,
    read_swarm: Callable[[Callable[..., str]], list[dict[str, Any]]],
) -> dict[str, Any]:
    import json
    import os

    project = spec["project"]
    if not isinstance(project, str) or re.fullmatch(PROVIDER_PROJECT_PATTERN, project) is None:
        raise ValueError("Invalid production project.")
    label = f"label=com.docker.compose.project={project}"
    project_root = compose_root / project
    existing = set(docker("volume", "ls", "--quiet").splitlines())
    volumes = sorted(
        (set(first_empty_volume_names(spec["volumes"])) & existing)
        | set(docker("volume", "ls", "--quiet", "--filter", label).splitlines())
    )
    if spec["apply"] and set(volumes) & set(spec["foreign_volume_names"]):
        raise ValueError("A selected volume is recorded for another lane.")
    first_empty_storage_snapshot(
        docker,
        {**spec, "retiring_volumes": volumes},
        compose_root=compose_root,
        read_swarm=read_swarm,
        retiring=True,
    )
    if project_root.exists() and any(
        os.path.ismount(Path(directory) / name)
        for directory, names, _ in os.walk(project_root)
        for name in names
    ):
        raise ValueError("A mount inside the project directory is outside the reset.")
    created: dict[str, str] = {}
    for volume in volumes:
        row = json.loads(docker("volume", "inspect", "--format", "{{json .}}", volume))
        if (
            row.get("Driver") != "local"
            or row.get("Options") not in (None, {})
            or (row.get("Labels") or {}).get("com.docker.compose.project", project) != project
        ):
            raise ValueError("A selected volume is not plain lane storage.")
        created[volume] = str(row.get("CreatedAt", ""))

    def lane_owned(mount: dict[str, Any]) -> bool:
        if mount.get("Type") == "tmpfs":
            return True
        if mount.get("Type") == "volume":
            name = str(mount.get("Name", ""))
            return name in volumes or re.fullmatch(r"[a-f0-9]{64}", name) is not None
        if mount.get("Type") == "bind":
            path = Path(str(mount.get("Source", ""))).resolve()
            return mount.get("RW") is False or path == project_root or project_root in path.parents
        return False

    containers = sorted(docker("ps", "-aq", "--no-trunc", "--filter", label).splitlines())
    if any(
        user not in containers
        for volume in volumes
        for user in docker("ps", "-aq", "--no-trunc", "--filter", f"volume={volume}").splitlines()
    ):
        raise ValueError("Another project's container uses a lane volume.")
    for container in containers:
        mounts = json.loads(
            docker("inspect", "--type", "container", "--format", "{{json .Mounts}}", container)
        )
        if not all(isinstance(mount, dict) and lane_owned(mount) for mount in mounts or []):
            raise ValueError("A lane container writes data outside the lane's own storage.")
    directory = os.stat(project_root) if project_root.exists() else None
    return {
        "containers": containers,
        "volumes": volumes,
        "volume_created_at": created,
        "networks": sorted(docker("network", "ls", "--quiet", "--filter", label).splitlines()),
        "project_directory": directory is not None,
        "project_directory_identity": (
            [directory.st_dev, directory.st_ino, directory.st_ctime_ns] if directory else []
        ),
    }


def never_live_storage_reset(
    docker: Callable[..., str],
    spec: dict[str, Any],
    *,
    compose_root: Path,
    read_swarm: Callable[[Callable[..., str]], list[dict[str, Any]]],
    digest: Callable[[object], str],
) -> dict[str, object]:
    import shutil

    inventory = never_live_storage_inventory(
        docker, spec, compose_root=compose_root, read_swarm=read_swarm
    )
    if not spec["apply"]:
        return {"inventory": inventory, "inventory_sha256": digest(inventory), "storage": ""}
    if digest(inventory) != spec["expected_inventory_sha256"]:
        raise ValueError("Production storage changed after review.")
    for container in inventory["containers"]:
        docker("rm", "--force", "--volumes", container, timeout=120)
    for volume in inventory["volumes"]:
        docker("volume", "rm", volume, timeout=120)
    for network in inventory["networks"]:
        docker("network", "rm", network)
    if inventory["project_directory"]:
        shutil.rmtree(compose_root / spec["project"])
    after = first_empty_storage_snapshot(
        docker, spec, compose_root=compose_root, read_swarm=read_swarm
    )
    return {
        "inventory": inventory,
        "inventory_sha256": digest(inventory),
        "storage": digest(after["selected"]),
    }


def never_live_storage_program(*, compose_root: Path = Path("/etc/dokploy/compose")) -> str:
    from control_plane.testing_application_capabilities import single_local_swarm_node

    return (
        "import base64,hashlib,json,re,subprocess,sys\nfrom pathlib import Path\n"
        "from typing import Any\nfrom collections.abc import Callable\n"
        + f"PROVIDER_PROJECT_PATTERN={PROVIDER_PROJECT_PATTERN!r}\n"
        + f"NATIVE_PROGRAM_SOURCE_SITE_LIMIT={native_copy_stream.NATIVE_PROGRAM_SOURCE_SITE_LIMIT}\n"
        + inspect.getsource(docker_daemon_authorization_denied)
        + "\n"
        + inspect.getsource(single_local_swarm_node)
        + "\n"
        + inspect.getsource(first_empty_volume_names)
        + "\n"
        + inspect.getsource(first_empty_storage_snapshot)
        + "\n"
        + inspect.getsource(never_live_storage_inventory)
        + "\n"
        + inspect.getsource(never_live_storage_reset)
        + "\nCOMPOSE_ROOT=Path("
        + repr(str(compose_root))
        + ")\n"
        + """
def docker(*arguments, timeout=8):
    result = subprocess.run(['docker', '--host', 'unix:///var/run/docker.sock', *arguments], capture_output=True, timeout=timeout)
    if result.returncode:
        if docker_daemon_authorization_denied(result.stderr):
            raise PermissionError('Docker request refused')
        raise ValueError('Docker request failed')
    if len(result.stdout) > 8 * 1024 * 1024:
        raise ValueError('Docker inventory exceeds bound')
    return result.stdout.decode('utf-8')
def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
try:
    spec = json.loads(base64.b64decode(sys.argv[1], validate=True))
    outcome = never_live_storage_reset(docker, spec, compose_root=COMPOSE_ROOT, read_swarm=single_local_swarm_node, digest=digest)
    result = {'type':'complete', 'binding':digest(spec), **outcome}
except PermissionError:
    result = {'type':'denied'}
except ValueError as error:
    result = {'type':'complete', 'binding':digest(spec), 'refused':str(error)[:500]}
except Exception as error:
    sites=[]
    failure_traceback=error.__traceback__
    while failure_traceback is not None:
        if failure_traceback.tb_frame.f_code.co_filename=='<string>': sites.append(failure_traceback.tb_lineno)
        failure_traceback=failure_traceback.tb_next
    result = {'type':'failed', 'sites':sites[-NATIVE_PROGRAM_SOURCE_SITE_LIMIT:]}
print(sys.argv[2] + json.dumps(result), flush=True)
"""
    )


def require_resettable_lane(store: PostgresRecordStore, product: str, context: str) -> OriginalLane:
    from control_plane.dokploy_target_setup_http import require_no_held_production_target_work
    from control_plane.odoo_stable_lane import ODOO_STABLE_LANE_BLOCKING_STATUSES

    original = require_unprotected_original_lane(store, product, context)
    lane = next(
        lane
        for lane in original.profile.lanes
        if (lane.context, lane.instance) == (context, "prod")
    )
    if (
        original.profile.production_use != "prelaunch"
        or lane.odoo_data_policy.data_authority != "resettable"
        or not lane.odoo_data_policy.allows_rebuild_source("empty")
    ):
        raise ValueError("Only a never-live production lane recorded as resettable can be reset.")
    if launchplane_release_unsettled(store, original.profile, context):
        raise ValueError("A release, promotion or capture on this lane has not finished cleanly.")
    require_no_held_production_target_work(
        store, context=context, target_id=original.target_id.target_id
    )
    if store.list_odoo_stable_target_replacement_operation_records(
        context_name=context, instance_name="prod", statuses=ODOO_STABLE_LANE_BLOCKING_STATUSES
    ):
        raise ValueError("An unfinished production operation still owns this lane.")
    return original


def recovered_failure(run: Any) -> str:
    """The failed step's operation when a stopped run's only failure was recovered."""
    steps = list(run.steps)
    failed = [index for index, step in enumerate(steps) if step.status == "fail"]
    if run.state != "stopped" or len(failed) != 1:
        return ""
    index = failed[0]
    recovery = steps[index + 1] if index + 1 < len(steps) else None
    if (
        recovery is None
        or recovery.kind != "recovery"
        or recovery.status != "pass"
        or any(step.status != "pass" for step in steps[:index])
        or any(step.status != "not_started" for step in steps[index + 2 :])
    ):
        return ""
    return str(steps[index].operation_id)


def launchplane_release_unsettled(
    store: PostgresRecordStore, profile: LaunchplaneProductProfileRecord, context: str
) -> bool:
    """A release, promotion or capture on the lane that has not finished cleanly.

    Finished releases do not block: while the product is prelaunch, its
    production_use record is the one authority that the lane holds nothing to keep.
    A failed or stopped one may still need reconciliation, so it blocks, unless it is
    a first release whose only failure Launchplane's automatic recovery recovered.
    """
    from control_plane.client_release import read_client_release_run
    from control_plane.contracts.release_review import AbsentProduction

    recovered: set[str] = set()
    for decision in store.list_release_review_decision_records(product=profile.product):
        if not decision.release_start:
            continue
        run = read_client_release_run(store=store, profile=profile, decision=decision)
        if run is None or run.state == "passed":
            continue
        operation_id = recovered_failure(run)
        if not operation_id or not isinstance(decision.checklist.production, AbsentProduction):
            return True
        recovered.add(operation_id)
    settled = {"pass", "cancelled"}
    return any(
        operation.status not in settled
        and not (operation.status == "fail" and operation.operation_id in recovered)
        for operation in store.list_odoo_prod_promotion_operation_records(
            product=profile.product, context_name=context, instance_name="prod"
        )
    ) or any(
        capture.status not in settled
        for capture in store.list_verireel_prod_backup_gate_operation_records(
            product=profile.product, context_name=context, instance_name="prod"
        )
    )


def _content_sha256(value: object) -> str:
    if value is not None and not isinstance(value, str):
        raise ValueError("Provider configuration text is not a string.")
    return hashlib.sha256((value or "").encode()).hexdigest()


def read_provider_state(*, host: str, token: str, target_id: str) -> ProviderState:
    payload = api.fetch_dokploy_target_payload(
        host=host, token=token, target_type="compose", target_id=target_id
    )
    project = payload.get("appName")
    automatic = payload.get("autoDeploy")
    if (
        not PROVIDER_FIELDS <= payload.keys()
        or payload.get("composeId") != target_id
        or not isinstance(project, str)
        or re.fullmatch(PROVIDER_PROJECT_PATTERN, project) is None
        or payload.get("composeType", "docker-compose") != "docker-compose"
        or payload.get("mounts") not in (None, [])
        or type(automatic) is not bool
    ):
        raise ValueError("The production compose is not a plain Compose target this reset clears.")
    server = native_copy_stream.require_registered_remote_server(payload.get("serverId"))
    history = api.list_deployments_for_target(
        host=host, token=token, target_type="compose", target_id=target_id, require_complete=True
    )
    if not all(api.deployment_is_terminal(row) for row in history):
        raise ValueError("A provider deployment is still running on this lane.")
    return ProviderState(
        project=project,
        server=server,
        configuration={
            "target_id": target_id,
            "project": project,
            "server": server,
            "env_sha256": _content_sha256(payload.get("env")),
            "compose_sha256": _content_sha256(payload.get("composeFile")),
            "automatic_deployment": automatic,
        },
        inputs_cleared=payload.get("env") in (None, "")
        and payload.get("composeFile") in (None, "")
        and automatic is False,
        deployment_ids=tuple(sorted(api.deployment_key(row) for row in history)),
    )


def run_storage_program(
    *, host: str, token: str, server: str, spec: dict[str, object]
) -> dict[str, object]:
    frames: list[dict[str, object]] = []
    native_copy_stream.run_managed_server_program(
        host=host,
        token=token,
        server_id=server,
        program=never_live_storage_program(),
        payload=spec,
        receive=frames.append,
        timeout_seconds=STORAGE_PROGRAM_TIMEOUT_SECONDS,
    )
    if any(frame.get("type") == "denied" for frame in frames):
        raise native_copy_stream.NativeSourceAuthorizationDenied("Production storage refused.")
    if (
        len(frames) != 1
        or frames[0].get("type") != "complete"
        or frames[0].get("binding") != nonvalidating_compact_sorted_json_sha256(spec)
    ):
        raise ValueError("The production storage step did not complete.")
    if isinstance(frames[0].get("refused"), str):
        raise ValueError(f"The lane's host refused: {frames[0]['refused']}")
    return frames[0]


def _inventory_sha256(frame: dict[str, object]) -> str:
    value = frame.get("inventory_sha256")
    if not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{64}", value) is None:
        raise ValueError("The production storage inventory is unbound.")
    return value


def _storage_spec(
    provider: ProviderState,
    volumes: tuple[str, ...],
    foreign_volume_names: tuple[str, ...],
    *,
    expected_inventory_sha256: str = "",
) -> dict[str, object]:
    return {
        "target_id": provider.configuration["target_id"],
        "project": provider.project,
        "server": provider.server,
        "volumes": volumes,
        "foreign_volume_names": foreign_volume_names,
        "apply": bool(expected_inventory_sha256),
        "expected_inventory_sha256": expected_inventory_sha256,
    }


def observe_reset(
    store: PostgresRecordStore, root: Path, product: str, context: str
) -> ResetObservation:
    from control_plane.odoo_first_release import first_release_recovery_backup_root

    lane = require_resettable_lane(store, product, context)
    runtime = store.list_runtime_environment_records()
    volumes = original_storage_volumes(runtime, context)
    foreign_volume_names = tuple(
        sorted(
            other_lane_volume_names(
                runtime,
                next(
                    record
                    for record in runtime
                    if (record.scope, record.context, record.instance)
                    == ("instance", context, "prod")
                ),
            )
        )
    )
    require_no_plaintext_runtime_credentials(original_runtime_read_set(runtime, context))
    try:
        first_release_recovery_backup_root(store, context)
    except click.ClickException as error:
        raise ValueError(f"The first release could not use this lane: {error.message}") from error
    host, token = source.read_dokploy_config(
        control_plane_root=root, database_url=store.database_url
    )
    provider = read_provider_state(host=host, token=token, target_id=lane.target_id.target_id)
    frame = run_storage_program(
        host=host,
        token=token,
        server=provider.server,
        spec=_storage_spec(provider, volumes, foreign_volume_names),
    )
    observation = ResetObservation(
        lane=lane,
        volumes=volumes,
        foreign_volume_names=foreign_volume_names,
        records=store.read_production_lane_records(context),
        provider=provider,
        storage=ResetStorageInventory.model_validate(frame["inventory"]),
        storage_inventory_sha256=_inventory_sha256(frame),
    )
    require_no_foreign_volume_claims(runtime, context, observation.storage.volumes)
    return observation


def require_no_foreign_volume_claims(
    runtime: tuple[RuntimeEnvironmentRecord, ...], context: str, volumes: tuple[str, ...]
) -> None:
    claims = sorted(
        f"{'[withheld]' if plain_setting_looks_like_credential(key, name) else name}"
        f" ({record.scope} {record.context or 'global'}"
        f"{'/' + record.instance if record.instance else ''} {key})"
        for record in runtime
        if (record.scope, record.context, record.instance) != ("instance", context, "prod")
        for key, value in record.env.items()
        for name in volume_claim_names(key, value)
        if name in volumes
    )
    if claims:
        raise ValueError(
            "Volumes on this lane's host are named by other runtime records: "
            + "; ".join(claims)
            + "."
        )


def _lane_fingerprint(lane: OriginalLane) -> str:
    return nonvalidating_compact_sorted_json_sha256(
        {
            "profile": lane.profile.model_dump(
                mode="json", exclude={"release_request", "updated_at"}
            ),
            "target": lane.target.model_dump(mode="json"),
            "target_id": lane.target_id.model_dump(mode="json"),
            "provider": lane.provider.model_dump(mode="json"),
        }
    )


def _retired_record_ids(records: ProductionLaneRecords) -> dict[str, tuple[str, ...]]:
    return {
        "deployments": tuple(record.record_id for record in records.deployments),
        "promotions": tuple(record.record_id for record in records.promotions),
        "backup_gates": tuple(record.record_id for record in records.backup_gates),
        "release_tuples": tuple(record.tuple_id for record in records.release_tuples),
        "inventory": (
            (f"{records.inventory.context}/{records.inventory.instance}",)
            if records.inventory is not None
            else ()
        ),
    }


def reset_plan(
    product: str, context: str, observation: ResetObservation, observed_at: datetime
) -> OdooProductionResetPlan:
    digest = nonvalidating_compact_sorted_json_sha256(
        {
            "observed_at": observed_at.isoformat(),
            "product": product,
            "context": context,
            "lane": _lane_fingerprint(observation.lane),
            "volumes": observation.volumes,
            "records": observation.records.model_dump(mode="json"),
            "provider": observation.provider.configuration,
            "provider_deployment_ids": observation.provider.deployment_ids,
            "storage": observation.storage_inventory_sha256,
        }
    )
    return OdooProductionResetPlan(
        product=product,
        context=context,
        target_id=observation.lane.target_id.target_id,
        retired_record_ids=_retired_record_ids(observation.records),
        provider_deployment_ids=observation.provider.deployment_ids,
        provider_inputs_cleared=observation.provider.inputs_cleared,
        storage=observation.storage,
        observed_at=observed_at,
        plan_sha256=digest,
    )


def reset_is_complete(observation: ResetObservation) -> bool:
    return (
        observation.records.is_empty()
        and observation.provider.inputs_cleared
        and not observation.provider.deployment_ids
        and observation.storage == ResetStorageInventory()
    )


@contextmanager
def reset_lock(store: PostgresRecordStore, product: str, context: str) -> Iterator[None]:
    from control_plane.dokploy_target_setup_http import first_production_target_lock_name

    with store.testing_replacement_execution_lock(
        first_production_target_lock_name(context)
    ) as check:
        if check is None:
            raise ValueError("Another production setup owns this context.")
        with store.odoo_synchronous_lane_reservation(
            product=product, context=context, instance="prod"
        ) as owner:
            if owner is not None:
                raise ValueError("An Odoo operation owns this production lane.")
            yield
        check()


def prove_empty(
    store: PostgresRecordStore, root: Path, plan: OdooProductionResetPlan
) -> OdooProductionResetPlan:
    from control_plane.odoo_first_release import first_release_production

    qualified = qualify_first_empty_storage(
        store,
        root=root,
        product=plan.product,
        context=plan.context,
        intent="runtime_credentials",
    )
    absent = first_release_production(store, plan.product, plan.context)
    return plan.model_copy(
        update={
            "empty_proved": True,
            "first_empty_plan_sha256": qualified.plan_sha256,
            "absent_production_authority_sha256": absent.authority_sha256,
        }
    )


def plan_reset(
    store: PostgresRecordStore, root: Path, request: OdooProductionResetRequest
) -> OdooProductionResetPlan:
    with reset_lock(store, request.product, request.context):
        observation = observe_reset(store, root, request.product, request.context)
        plan = reset_plan(request.product, request.context, observation, datetime.now(UTC))
        if reset_is_complete(observation):
            return prove_empty(store, root, plan)
        return plan


def _update_compose(*, host: str, token: str, target_id: str, fields: api.JsonObject) -> None:
    api.dokploy_request(
        host=host,
        token=token,
        path="/api/compose.update",
        method="POST",
        payload={"composeId": target_id, **fields},
    )


def _require_provider_unchanged(*, host: str, token: str, observation: ResetObservation) -> None:
    current = read_provider_state(
        host=host, token=token, target_id=observation.lane.target_id.target_id
    )
    if (
        current.configuration
        != {**observation.provider.configuration, "automatic_deployment": False}
        or current.deployment_ids != observation.provider.deployment_ids
    ):
        raise ValueError("The production compose changed during the reset.")


def _remove_finished_history(*, host: str, token: str, observation: ResetObservation) -> None:
    target_id = observation.lane.target_id.target_id
    if read_provider_state(host=host, token=token, target_id=target_id).deployment_ids != (
        observation.provider.deployment_ids
    ):
        raise ValueError("Provider history changed during the reset.")
    for deployment_id in observation.provider.deployment_ids:
        api.dokploy_request(
            host=host,
            token=token,
            path="/api/deployment.removeDeployment",
            method="POST",
            payload={"deploymentId": deployment_id},
        )
    after = read_provider_state(host=host, token=token, target_id=target_id)
    if (
        not after.inputs_cleared
        or after.deployment_ids
        or (after.project, after.server)
        != (observation.provider.project, observation.provider.server)
    ):
        raise ValueError("The production compose did not clear.")


def _reviewed_observation(
    store: PostgresRecordStore, root: Path, request: OdooProductionResetRequest
) -> tuple[ResetObservation, OdooProductionResetPlan]:
    observed_at = request.reviewed_observed_at
    if (
        observed_at is None
        or not 0 <= (datetime.now(UTC) - observed_at).total_seconds() < REVIEW_SECONDS
    ):
        raise ValueError("The reset review is missing or stale; run a fresh dry run.")
    observation = observe_reset(store, root, request.product, request.context)
    plan = reset_plan(request.product, request.context, observation, observed_at)
    if plan.plan_sha256 != request.reviewed_plan_sha256:
        raise ValueError("The production lane changed after review.")
    return observation, plan


def _require_unchanged_lane(
    store: PostgresRecordStore, request: OdooProductionResetRequest, observation: ResetObservation
) -> None:
    current = require_resettable_lane(store, request.product, request.context)
    if _lane_fingerprint(current) != _lane_fingerprint(observation.lane):
        raise ValueError("The production lane's records changed during the reset.")


def apply_reset(
    store: PostgresRecordStore,
    root: Path,
    request: OdooProductionResetRequest,
    *,
    retired_by: str,
    mutation: Callable[[OdooProductionResetPlan], DbOnlyMutationRequest],
) -> tuple[str, OdooProductionResetPlan]:
    with reset_lock(store, request.product, request.context):
        observation, plan = _reviewed_observation(store, root, request)
        target_id = observation.lane.target_id.target_id
        host, token = source.read_dokploy_config(
            control_plane_root=root, database_url=store.database_url
        )
        if observation.provider.configuration["automatic_deployment"]:
            _update_compose(
                host=host, token=token, target_id=target_id, fields={"autoDeploy": False}
            )
        require_quiescent_testing_provider_work(host=host, token=token, target_id=target_id)
        _require_provider_unchanged(host=host, token=token, observation=observation)
        _require_unchanged_lane(store, request, observation)
        run_storage_program(
            host=host,
            token=token,
            server=observation.provider.server,
            spec=_storage_spec(
                observation.provider,
                observation.volumes,
                observation.foreign_volume_names,
                expected_inventory_sha256=observation.storage_inventory_sha256,
            ),
        )
        _require_provider_unchanged(host=host, token=token, observation=observation)
        _require_unchanged_lane(store, request, observation)
        if not observation.provider.inputs_cleared:
            _update_compose(
                host=host,
                token=token,
                target_id=target_id,
                fields={"env": "", "composeFile": "", "autoDeploy": False},
            )
        _remove_finished_history(host=host, token=token, observation=observation)
        _require_unchanged_lane(store, request, observation)
        applied = plan.model_copy(
            update={
                "applied": True,
                "retired": RetiredProductionRecords(
                    retired_at=datetime.now(UTC).isoformat(),
                    retired_by=retired_by,
                    reason=request.reason,
                    provider_deployment_ids=observation.provider.deployment_ids,
                    records=observation.records,
                ),
            }
        )
        status, _ = store.retire_production_lane_records(
            context=request.context, expected=observation.records, mutation=mutation(applied)
        )
        return status, applied
