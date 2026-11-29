"""Inspect resource custody for the in-place testing drill."""

from control_plane.dokploy.compose import ODOO_DATABASE_DATA_DIRECTORY
from control_plane.dokploy import api, source
from control_plane.dokploy.native_copy_stream import inspect_native_testing_receiver
from control_plane.launchplane_mutations import control_plane_root
from control_plane.odoo_runtime_reads import assert_selection_current, select_stable_runtime
from control_plane.odoo_testing_restore import (
    FreshOdooTestingGeneration,
    generation_binding,
)
from control_plane.storage.postgres import PostgresRecordStore
from control_plane.integration_readback import INTEGRATION_READBACK_PASSED_PATH


class DrillCopyInspectionUnreadable(ValueError):
    pass


class DrillCopyAlreadyServing(ValueError):
    """A reclaimed copy may already contain a tester's work."""


def testing_drill_environment(store: PostgresRecordStore, context: str) -> dict[str, str]:
    environment: dict[str, str] = {}
    for scope in ("context", "instance"):
        for record in store.list_runtime_environment_records(context_name=context):
            if record.scope == scope and record.instance == (
                "testing" if scope == "instance" else ""
            ):
                environment.update({key: str(value) for key, value in record.env.items()})
    store.read_dokploy_target_record(context_name=context, instance_name="testing")
    return environment


def inspect_drill_testing_copy(
    store: PostgresRecordStore,
    generation: FreshOdooTestingGeneration,
    *,
    history_generation: FreshOdooTestingGeneration | None = None,
    history_database: str = "",
) -> None:
    profile = store.read_product_profile_record(generation.product)
    selection = select_stable_runtime(store, profile, "testing")
    if selection.identity.context != generation.context:
        raise ValueError("Testing runtime belongs to another context.")
    target = store.read_dokploy_target_record(
        context_name=generation.context, instance_name="testing"
    )
    target_id = store.read_dokploy_target_id_record(
        context_name=generation.context, instance_name="testing"
    )
    if target.target_type != "compose" or target_id.target_id != generation.target_id:
        raise ValueError("Testing runtime belongs to another target.")
    host, token = source.read_dokploy_config(
        control_plane_root=control_plane_root(), database_url=store.database_url
    )
    provider = api.fetch_dokploy_target_payload(
        host=host, token=token, target_type="compose", target_id=target_id.target_id
    )
    if str(provider.get("name") or "") != target.target_name:
        raise ValueError("Testing provider target changed.")
    environment = testing_drill_environment(store, generation.context)
    database = environment.get("ODOO_DB_NAME", "")
    history = history_generation or generation
    history_database = history_database or database
    frames: list[dict[str, object]] = []
    inspect_native_testing_receiver(
        host=host,
        token=token,
        server_id=str(provider.get("serverId") or ""),
        spec={
            "generation": generation.model_dump(mode="json"),
            "compose_project": str(provider.get("appName") or ""),
            "image_reference": selection.identity.image_reference,
            "database_name": history_database,
            "usage_database_names": [database, history_database],
            "database_data_directory": ODOO_DATABASE_DATA_DIRECTORY,
            "copy_binding_sha256": generation_binding(history),
            "workflow_environment": {},
            "usage_only": True,
            "usage_reclaim": history_generation is not None,
            "usage_new_database": generation.drill_database,
            "web_gate_path": INTEGRATION_READBACK_PASSED_PATH,
        },
        receive=frames.append,
    )
    assert_selection_current(store, selection)
    require_drill_copy_inspection(frames)


def require_drill_copy_inspection(frames: list[dict[str, object]]) -> None:
    if frames == [{"type": "complete", "new_copy_serving": True}]:
        raise DrillCopyAlreadyServing("The new testing copy has already been opened.")
    if frames != [{"type": "complete", "resources_qualified": True}]:
        raise DrillCopyInspectionUnreadable("Testing copy resource evidence is unreadable.")
