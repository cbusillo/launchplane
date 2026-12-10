import json
import shutil
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
import unittest
from unittest.mock import patch

from control_plane.contracts.backup_gate_record import BackupGateRecord
from control_plane.contracts.canonical_json import nonvalidating_compact_sorted_json_sha256
from control_plane.contracts.release_tuple_record import ReleaseTupleRecord
from control_plane.contracts.runtime_environment_record import RuntimeEnvironmentRecord
from control_plane.dokploy import api, native_copy_stream
from control_plane.odoo_first_empty_inputs import (
    FIRST_RELEASE_ABSENCE_SOURCE,
    resolve_first_empty_authority,
)
from control_plane.odoo_production_reset import (
    OdooProductionResetPlan,
    OdooProductionResetRequest,
    apply_reset,
    never_live_storage_reset,
    plan_reset,
    require_resettable_lane,
)
from control_plane.storage.postgres import DbOnlyMutationRequest
from tests.support.auth import scoped_agent_transport
from tests.support.http import request
from tests.test_odoo_first_empty_inputs import FirstEmptyInputsFixture

PROJECT = "example-prod"
PROJECT_LABEL = "com.docker.compose.project"


class FakeDocker:
    def __init__(self, root: Path) -> None:
        self.volume_root = root / "docker" / "volumes"
        self.volume_root.mkdir(parents=True)
        self.volumes: dict[str, dict[str, Any]] = {}
        self.containers: dict[str, dict[str, Any]] = {}
        self.networks: dict[str, dict[str, Any]] = {}

    def add_volume(self, name: str, *, labels: dict[str, str] | None = None, **extra: Any) -> None:
        backing = self.volume_root / name / "_data"
        backing.mkdir(parents=True)
        (backing / "content").write_text("fictional data")
        self.volumes[name] = {"Labels": labels or {}, **extra}

    def add_container(self, identifier: str, *, project: str, mounts: list[dict[str, Any]]) -> None:
        self.containers[identifier] = {
            "Id": identifier,
            "Name": identifier,
            "Labels": {PROJECT_LABEL: project} if project else {},
            "Mounts": mounts,
        }

    @staticmethod
    def _selected(rows: dict[str, Any], arguments: tuple[str, ...]) -> list[str]:
        if "--filter" not in arguments:
            return sorted(rows)
        selector = arguments[arguments.index("--filter") + 1]
        if selector.startswith("volume="):
            return sorted(
                name
                for name, row in rows.items()
                if any(
                    mount.get("Name") == selector.removeprefix("volume=") for mount in row["Mounts"]
                )
            )
        key, _, value = (
            arguments[arguments.index("--filter") + 1].removeprefix("label=").partition("=")
        )
        return sorted(name for name, row in rows.items() if row.get("Labels", {}).get(key) == value)

    def __call__(self, *arguments: str, timeout: int = 8) -> str:
        del timeout
        if arguments[0] == "info":
            return json.dumps(
                {
                    "DockerRootDir": str(self.volume_root.parent),
                    "Swarm": {"LocalNodeState": "inactive"},
                }
            )
        if arguments[:2] == ("volume", "ls"):
            return "\n".join(self._selected(self.volumes, arguments))
        if arguments[:2] == ("volume", "inspect") and arguments[3] == "{{json .Options}}":
            return json.dumps(self.volumes[arguments[4]].get("Options"))
        if arguments[:2] == ("volume", "inspect"):
            return "\n".join(
                json.dumps(
                    {
                        "Name": name,
                        "Driver": "local",
                        "Mountpoint": str(self.volume_root / name / "_data"),
                        **self.volumes[name],
                    }
                )
                for name in arguments[4:]
            )
        if arguments[:2] == ("volume", "rm"):
            if any(
                mount.get("Name") == arguments[2]
                for row in self.containers.values()
                for mount in row["Mounts"]
            ):
                raise ValueError("volume in use")
            del self.volumes[arguments[2]]
            shutil.rmtree(self.volume_root / arguments[2])
            return ""
        if arguments[0] == "ps":
            return "\n".join(self._selected(self.containers, arguments))
        if arguments[0] == "inspect" and arguments[4] == "{{json .Mounts}}":
            return json.dumps(self.containers[arguments[5]]["Mounts"])
        if arguments[0] == "inspect":
            return "\n".join(json.dumps(self.containers[name]) for name in arguments[5:])
        if arguments[0] == "rm":
            del self.containers[arguments[-1]]
            return ""
        if arguments[:2] == ("network", "ls"):
            return "\n".join(self._selected(self.networks, arguments))
        if arguments[:2] == ("network", "rm"):
            del self.networks[arguments[2]]
            return ""
        raise AssertionError(arguments)


class NeverLiveStorageResetTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.compose_root = self.root / "compose"
        self.docker = FakeDocker(self.root)
        self.spec: dict[str, Any] = {
            "project": PROJECT,
            "volumes": ["db", "data", "logs"],
            "foreign_volume_names": ["other-db", "other-db-filestore"],
            "apply": False,
            "expected_inventory_sha256": "",
        }
        for name in ("db", "data", "logs", "data-filestore"):
            self.docker.add_volume(name)
        self.docker.add_volume(f"{PROJECT}_cache", labels={PROJECT_LABEL: PROJECT})
        self.docker.add_container(
            "web",
            project=PROJECT,
            mounts=[
                {"Type": "volume", "Name": "data", "Source": "/fictional/data"},
                {"Type": "bind", "Source": "/etc/localtime", "RW": False},
            ],
        )
        self.docker.add_container(
            "database",
            project=PROJECT,
            mounts=[{"Type": "volume", "Name": "db", "Source": "/fictional/db"}],
        )
        self.docker.networks["network-1"] = {"Labels": {PROJECT_LABEL: PROJECT}}
        (self.compose_root / PROJECT / "code").mkdir(parents=True)
        (self.compose_root / PROJECT / "code" / "docker-compose.yml").write_text("services: {}")
        self.docker.add_volume("other-db")
        self.docker.add_container(
            "other",
            project="other-prod",
            mounts=[{"Type": "volume", "Name": "other-db", "Source": "/fictional/other"}],
        )

    def run_reset(self, **spec: Any) -> dict[str, Any]:
        return never_live_storage_reset(
            self.docker,
            {**self.spec, **spec},
            compose_root=self.compose_root,
            read_swarm=lambda _: [],
            digest=nonvalidating_compact_sorted_json_sha256,
        )

    def test_reset_removes_only_the_lane_stack_and_storage_then_proves_it_empty(self) -> None:
        review = self.run_reset()
        self.assertEqual(
            review["inventory"]["volumes"],
            sorted(["db", "data", "logs", "data-filestore", f"{PROJECT}_cache"]),
        )
        self.assertEqual(review["inventory"]["containers"], ["database", "web"])

        outcome = self.run_reset(apply=True, expected_inventory_sha256=review["inventory_sha256"])

        self.assertRegex(outcome["storage"], r"^[a-f0-9]{64}$")
        self.assertEqual(sorted(self.docker.volumes), ["other-db"])
        self.assertEqual(sorted(self.docker.containers), ["other"])
        self.assertEqual(self.docker.networks, {})
        self.assertFalse((self.compose_root / PROJECT).exists())
        self.assertTrue((self.docker.volume_root / "other-db" / "_data" / "content").exists())

    def test_reset_refuses_storage_that_changed_after_review(self) -> None:
        review = self.run_reset()
        self.docker.add_volume(f"{PROJECT}_late", labels={PROJECT_LABEL: PROJECT})

        with self.assertRaises(ValueError):
            self.run_reset(apply=True, expected_inventory_sha256=review["inventory_sha256"])

        self.assertIn("db", self.docker.volumes)
        self.assertIn("web", self.docker.containers)

    def test_reset_refuses_a_lane_volume_that_another_project_uses(self) -> None:
        self.docker.containers["other"]["Mounts"].append(
            {"Type": "volume", "Name": f"{PROJECT}_cache", "Source": "/fictional/cache"}
        )
        with self.assertRaises(ValueError):
            self.run_reset()

    def test_apply_refuses_a_volume_another_lane_claimed_after_review(self) -> None:
        self.docker.add_volume(f"{PROJECT}_shared", labels={PROJECT_LABEL: PROJECT})
        review = self.run_reset()
        with self.assertRaises(ValueError):
            self.run_reset(
                apply=True,
                expected_inventory_sha256=review["inventory_sha256"],
                foreign_volume_names=[f"{PROJECT}_shared"],
            )
        self.assertIn(f"{PROJECT}_shared", self.docker.volumes)

    def test_a_volume_recreated_under_the_same_name_does_not_match_the_review(self) -> None:
        review = self.run_reset()
        self.docker.volumes["db"]["CreatedAt"] = "2026-12-05T12:00:00Z"
        with self.assertRaises(ValueError):
            self.run_reset(apply=True, expected_inventory_sha256=review["inventory_sha256"])
        self.assertIn("web", self.docker.containers)

    def test_an_unlabelled_volume_that_only_shares_the_prefix_is_never_deleted(self) -> None:
        self.docker.add_volume(f"{PROJECT}_host-backup")
        with self.assertRaises(ValueError):
            self.run_reset()
        self.assertIn(f"{PROJECT}_host-backup", self.docker.volumes)

    def test_another_container_binding_into_an_extra_lane_volume_refuses(self) -> None:
        self.docker.containers["other"]["Mounts"] = [
            {
                "Type": "bind",
                "Source": str(self.docker.volume_root / f"{PROJECT}_cache" / "_data" / "reports"),
                "RW": True,
            }
        ]
        with self.assertRaises(ValueError):
            self.run_reset()

    def test_reset_refuses_a_prefix_volume_labelled_for_another_project(self) -> None:
        self.docker.add_volume(f"{PROJECT}_reports", labels={PROJECT_LABEL: "other-prod"})
        with self.assertRaises(ValueError):
            self.run_reset()

    def test_reset_refuses_another_container_that_binds_into_lane_storage(self) -> None:
        for source in (
            self.docker.volume_root / "db" / "_data",
            self.compose_root / PROJECT / "code",
        ):
            with self.subTest(str(source)):
                self.docker.containers["other"]["Mounts"] = [
                    {"Type": "bind", "Source": str(source), "RW": True}
                ]
                with self.assertRaisesRegex(ValueError, "container other"):
                    self.run_reset()
        self.assertIn("db", self.docker.volumes)

    def test_reset_refuses_a_lane_that_writes_data_outside_its_own_storage(self) -> None:
        self.docker.containers["web"]["Mounts"].append(
            {"Type": "bind", "Source": "/srv/shared-business-files", "RW": True}
        )
        with self.assertRaises(ValueError):
            self.run_reset()

        self.docker.containers["web"]["Mounts"].pop()
        self.docker.volumes["data"]["Options"] = {"type": "none", "o": "bind", "device": "/srv/x"}
        with self.assertRaises(ValueError):
            self.run_reset()


class ResettableLaneFixture(FirstEmptyInputsFixture):
    def setUp(self) -> None:
        super().setUp()
        self.profile = self.make_resettable(self.profile)
        self.store.write_product_profile_record(self.profile)
        self.store.write_runtime_environment_record(
            self.runtime.model_copy(
                update={
                    "env": {
                        **self.runtime.env,
                        "ODOO_BACKUP_ROOT": "/volumes/data/backups/launchplane",
                    }
                }
            )
        )
        self.release_tuple = ReleaseTupleRecord(
            tuple_id="starter-tuple",
            context=self.context,
            channel="prod",
            artifact_id="artifact-starter",
            repo_shas={"tenant": "8997598"},
            provenance="ship",
            minted_at="2026-07-29T20:59:36Z",
        )
        self.backup_gate = BackupGateRecord(
            record_id="starter-gate",
            context=self.context,
            instance="prod",
            created_at="2026-07-29T20:59:00Z",
            source="fictional-starter",
        )
        self.store.write_release_tuple_record(self.release_tuple)
        self.store.write_backup_gate_record(self.backup_gate)
        self.stack_present = True

    @staticmethod
    def receipt(key: str) -> Callable[[OdooProductionResetPlan], DbOnlyMutationRequest]:
        def build(plan: OdooProductionResetPlan) -> DbOnlyMutationRequest:
            return DbOnlyMutationRequest(
                scope="director-fixture",
                route_path="/v1/odoo-production-reset",
                idempotency_key=key,
                request_fingerprint="f" * 64,
                lease_owner="trace",
                response_status_code=202,
                response_trace_id="trace",
                response_payload={"result": plan.model_dump(mode="json")},
            )

        return build

    def observe(
        self, *, payload: dict[str, object], receive: Callable[[dict[str, object]], None], **_: Any
    ) -> None:
        if "apply" not in payload:
            super().observe(payload=payload, receive=receive)
            return
        inventory = {
            "containers": ["web"] if self.stack_present else [],
            "volumes": ["db"] if self.stack_present else [],
            "networks": [],
            "project_directory": self.stack_present,
        }
        if payload["apply"]:
            self.stack_present = False
        receive(
            {
                "type": "complete",
                "binding": nonvalidating_compact_sorted_json_sha256(payload),
                "inventory": inventory,
                "inventory_sha256": nonvalidating_compact_sorted_json_sha256(inventory),
                "storage": "",
            }
        )

    def plan_stub(self, records: Any) -> OdooProductionResetPlan:
        return OdooProductionResetPlan.model_validate(
            {
                "product": self.profile.product,
                "context": self.context,
                "target_id": "compose-original",
                "retired_record_ids": {},
                "provider_deployment_ids": [],
                "provider_inputs_cleared": True,
                "storage": {},
                "observed_at": "2026-12-05T00:00:00Z",
                "plan_sha256": "a" * 64,
                "retired": {
                    "retired_at": "2026-12-05T00:00:00Z",
                    "retired_by": "director-fixture",
                    "reason": "Reset the starter",
                    "records": records.model_dump(mode="json"),
                },
            }
        )

    @staticmethod
    def make_resettable(profile: Any, **policy: Any) -> Any:
        lanes = tuple(
            lane.model_copy(
                update={
                    "odoo_data_policy": lane.odoo_data_policy.model_copy(
                        update={
                            "data_authority": "resettable",
                            "allowed_rebuild_sources": ("empty",),
                            **policy,
                        }
                    )
                }
            )
            if lane.instance == "prod"
            else lane
            for lane in profile.lanes
        )
        return profile.model_copy(update={"production_use": "prelaunch", "lanes": lanes})


class ResettableLaneTests(ResettableLaneFixture):
    def test_only_a_never_live_resettable_lane_without_launchplane_releases_resets(self) -> None:
        require_resettable_lane(self.store, self.profile.product, self.context)
        refusals = {
            "live": self.profile.model_copy(update={"production_use": "live"}),
            "unknown use": self.profile.model_copy(update={"production_use": "unknown"}),
            "unknown data": self.make_resettable(
                self.profile, data_authority="unknown", allowed_rebuild_sources=()
            ),
        }
        for name, profile in refusals.items():
            with self.subTest(name):
                self.store.write_product_profile_record(profile)
                with self.assertRaises(ValueError):
                    require_resettable_lane(self.store, self.profile.product, self.context)
        self.store.write_product_profile_record(self.profile)

    def test_finished_production_operations_do_not_block_but_unfinished_ones_do(self) -> None:
        def operations(**query: Any) -> tuple[str, ...]:
            return () if query.get("statuses") else ("finished-starter-setup",)

        with patch.object(
            self.store, "list_odoo_stable_target_replacement_operation_records", operations
        ):
            require_resettable_lane(self.store, self.profile.product, self.context)
        with patch.object(
            self.store,
            "list_odoo_stable_target_replacement_operation_records",
            return_value=("running-replacement",),
        ):
            with self.assertRaises(ValueError):
                require_resettable_lane(self.store, self.profile.product, self.context)

    def test_a_prelaunch_lane_resets_after_an_accepted_release_and_a_live_lane_does_not(
        self,
    ) -> None:
        finished = {
            "list_release_review_decision_records": (
                SimpleNamespace(decision="accepted", release_start="promote_with_rollback_drill"),
            ),
            "list_odoo_prod_promotion_operation_records": (SimpleNamespace(status="pass"),),
            "list_verireel_prod_backup_gate_operation_records": (
                SimpleNamespace(status="pass"),
                SimpleNamespace(status="cancelled"),
            ),
        }
        self.store.write_backup_gate_record(
            self.backup_gate.model_copy(
                update={"record_id": "released-gate", "source": FIRST_RELEASE_ABSENCE_SOURCE}
            )
        )
        stopped = SimpleNamespace(state="passed")
        with (
            patch.object(
                self.store,
                "list_release_review_decision_records",
                return_value=finished["list_release_review_decision_records"],
            ),
            patch.object(
                self.store,
                "list_odoo_prod_promotion_operation_records",
                return_value=finished["list_odoo_prod_promotion_operation_records"],
            ),
            patch.object(
                self.store,
                "list_verireel_prod_backup_gate_operation_records",
                return_value=finished["list_verireel_prod_backup_gate_operation_records"],
            ),
            patch("control_plane.client_release.read_client_release_run", return_value=stopped),
        ):
            require_resettable_lane(self.store, self.profile.product, self.context)
            self.store.write_product_profile_record(
                self.profile.model_copy(update={"production_use": "live"})
            )
            with self.assertRaises(ValueError):
                require_resettable_lane(self.store, self.profile.product, self.context)
            self.store.write_product_profile_record(self.profile)
            unfinished = {
                "promotion": (
                    "list_odoo_prod_promotion_operation_records",
                    "reconciliation_required",
                ),
                "failed promotion": ("list_odoo_prod_promotion_operation_records", "fail"),
                "capture": ("list_verireel_prod_backup_gate_operation_records", "running"),
                "failed capture": ("list_verireel_prod_backup_gate_operation_records", "fail"),
            }
            for name, (listing, status) in unfinished.items():
                with self.subTest(name):
                    with patch.object(
                        self.store,
                        listing,
                        return_value=(SimpleNamespace(status=status, operation_id="unrelated-op"),),
                    ):
                        with self.assertRaises(ValueError):
                            require_resettable_lane(self.store, self.profile.product, self.context)
            for state in ("waiting", "running", "stopped"):
                with self.subTest(release=state):
                    with patch(
                        "control_plane.client_release.read_client_release_run",
                        return_value=SimpleNamespace(state=state, steps=[]),
                    ):
                        with self.assertRaises(ValueError):
                            require_resettable_lane(self.store, self.profile.product, self.context)
            step = SimpleNamespace
            recovered = SimpleNamespace(
                state="stopped",
                steps=[
                    step(kind="backup", status="pass", operation_id="backup-op"),
                    step(kind="promote", status="fail", operation_id="promote-op"),
                    step(kind="recovery", status="pass", operation_id="recovery-op"),
                    step(kind="rollback", status="not_started", operation_id="rollback-op"),
                ],
            )
            unrecovered = SimpleNamespace(
                state="stopped", steps=[*recovered.steps[:2], *recovered.steps[3:]]
            )
            from control_plane.contracts.release_review import AbsentProduction

            first_release = SimpleNamespace(
                decision="accepted",
                release_start="promote_with_rollback_drill",
                checklist=SimpleNamespace(production=AbsentProduction.model_construct()),
            )
            later_release = SimpleNamespace(
                decision="accepted",
                release_start="promote_with_rollback_drill",
                checklist=SimpleNamespace(production=SimpleNamespace(artifact_id="earlier")),
            )
            failed = (SimpleNamespace(status="fail", operation_id="promote-op"),)
            other = (SimpleNamespace(status="fail", operation_id="other-op"),)
            for name, decision, run, promotions, refused in (
                ("recovered", first_release, recovered, failed, False),
                ("recovered later release", later_release, recovered, failed, True),
                ("unrecovered", first_release, unrecovered, failed, True),
                ("another failure", first_release, recovered, other, True),
            ):
                with self.subTest(name):
                    with (
                        patch.object(
                            self.store,
                            "list_release_review_decision_records",
                            return_value=(decision,),
                        ),
                        patch(
                            "control_plane.client_release.read_client_release_run",
                            return_value=run,
                        ),
                        patch.object(
                            self.store,
                            "list_odoo_prod_promotion_operation_records",
                            return_value=promotions,
                        ),
                    ):
                        if refused:
                            with self.assertRaises(ValueError):
                                require_resettable_lane(
                                    self.store, self.profile.product, self.context
                                )
                        else:
                            require_resettable_lane(self.store, self.profile.product, self.context)

    def test_retiring_records_clears_production_history_and_keeps_them_in_the_receipt(
        self,
    ) -> None:
        with self.assertRaises(ValueError):
            resolve_first_empty_authority(self.store, self.profile.product, self.context)
        records = self.store.read_production_lane_records(self.context)
        self.assertEqual(records.release_tuples, (self.release_tuple,))

        status, receipt = self.store.retire_production_lane_records(
            context=self.context,
            expected=records,
            mutation=self.receipt("retire")(self.plan_stub(records)),
        )

        self.assertEqual(status, "written")
        self.assertTrue(self.store.read_production_lane_records(self.context).is_empty())
        resolve_first_empty_authority(self.store, self.profile.product, self.context)
        self.assertEqual(
            receipt.response_payload["result"]["retired"]["records"]["release_tuples"][0][
                "tuple_id"
            ],
            "starter-tuple",
        )

    def test_retiring_refuses_records_that_changed_after_review(self) -> None:
        records = self.store.read_production_lane_records(self.context)
        self.store.write_backup_gate_record(
            self.backup_gate.model_copy(update={"record_id": "late"})
        )

        with self.assertRaises(ValueError):
            self.store.retire_production_lane_records(
                context=self.context,
                expected=records,
                mutation=self.receipt("changed")(self.plan_stub(records)),
            )

        self.assertEqual(len(self.store.read_production_lane_records(self.context).backup_gates), 2)


class ProductionResetFlowTests(ResettableLaneFixture):
    def setUp(self) -> None:
        super().setUp()
        self.provider_payload.update(
            {"env": "ODOO_DB_NAME=starter", "composeFile": "services: {}", "autoDeploy": True}
        )
        self.history = [{"deploymentId": "starter-deploy", "status": "done"}]
        self.enterContext(
            patch.object(
                api, "list_deployments_for_target", side_effect=lambda **_: list(self.history)
            )
        )
        self.provider_writes: list[tuple[str, dict[str, Any]]] = []
        self.enterContext(patch.object(api, "dokploy_request", side_effect=self.provider_write))

    def provider_write(
        self, *, path: str, method: str = "GET", payload: dict[str, Any] | None = None, **_: Any
    ) -> object:
        if path == "/api/deployment.allByType":
            return [
                {
                    **row,
                    "composeId": "compose-original",
                    "startedAt": "2026-07-29T20:59:36Z",
                    "finishedAt": "2026-07-29T21:00:36Z",
                }
                for row in self.history
            ]
        if method == "GET":
            return []
        assert payload is not None
        self.provider_writes.append((path, payload))
        if path == "/api/compose.update":
            self.provider_payload.update(
                {key: value for key, value in payload.items() if key != "composeId"}
            )
        if path == "/api/deployment.removeDeployment":
            self.history = [
                row for row in self.history if row["deploymentId"] != payload["deploymentId"]
            ]
        return None

    def request(self, **fields: Any) -> OdooProductionResetRequest:
        return OdooProductionResetRequest(
            product=self.profile.product,
            context=self.context,
            reason="Reset the never-live starter",
            **fields,
        )

    def apply(self, plan: OdooProductionResetPlan) -> tuple[str, OdooProductionResetPlan]:
        return apply_reset(
            self.store,
            Path("/fictional"),
            self.request(
                mode="apply",
                reviewed_plan_sha256=plan.plan_sha256,
                reviewed_observed_at=plan.observed_at,
            ),
            retired_by="director-fixture",
            mutation=self.receipt("apply"),
        )

    def test_reviewed_reset_empties_the_lane_and_the_first_release_branch_qualifies(self) -> None:
        plan = plan_reset(self.store, Path("/fictional"), self.request())
        self.assertFalse(plan.empty_proved)
        self.assertEqual(plan.provider_deployment_ids, ("starter-deploy",))
        self.assertEqual(plan.retired_record_ids["release_tuples"], ("starter-tuple",))

        status, applied = self.apply(plan)

        self.assertEqual(status, "written")
        self.assertTrue(applied.applied)
        self.assertEqual(
            self.provider_writes,
            [
                ("/api/compose.update", {"composeId": "compose-original", "autoDeploy": False}),
                (
                    "/api/compose.update",
                    {
                        "composeId": "compose-original",
                        "env": "",
                        "composeFile": "",
                        "autoDeploy": False,
                    },
                ),
                ("/api/deployment.removeDeployment", {"deploymentId": "starter-deploy"}),
            ],
        )
        again = plan_reset(self.store, Path("/fictional"), self.request())
        self.assertTrue(again.empty_proved)

    def test_a_capture_taken_before_the_first_release_still_lets_the_lane_reset_and_qualify(
        self,
    ) -> None:
        capture = SimpleNamespace(
            operation_id="director-capture",
            backup_record_id="director-capture-backup",
            status="pass",
            authorization=SimpleNamespace(release_decision_record_id=""),
        )
        self.store.write_backup_gate_record(
            self.backup_gate.model_copy(
                update={"record_id": "director-capture-backup", "source": "production-backup"}
            )
        )
        self.enterContext(
            patch.object(
                self.store,
                "list_verireel_prod_backup_gate_operation_records",
                return_value=(capture,),
            )
        )

        status, _ = self.apply(plan_reset(self.store, Path("/fictional"), self.request()))

        self.assertEqual(status, "written")
        self.assertTrue(plan_reset(self.store, Path("/fictional"), self.request()).empty_proved)

    def test_a_lane_changed_after_review_is_not_touched(self) -> None:
        plan = plan_reset(self.store, Path("/fictional"), self.request())
        self.history.append({"deploymentId": "late-deploy", "status": "done"})

        with self.assertRaises(ValueError):
            self.apply(plan)

        self.assertEqual(self.provider_writes, [])
        self.assertTrue(self.stack_present)

    def test_plan_names_the_runtime_record_that_claims_a_lane_volume(self) -> None:
        self.store.write_runtime_environment_record(
            RuntimeEnvironmentRecord(
                scope="context",
                context=self.context,
                env={"ODOO_DB_VOLUME": "db"},
                updated_at=self.target.updated_at,
            )
        )

        with self.assertRaisesRegex(ValueError, rf"db \(context {self.context} ODOO_DB_VOLUME\)"):
            plan_reset(self.store, Path("/fictional"), self.request())

        self.assertEqual(self.provider_writes, [])

    def test_a_host_refusal_reaches_the_caller_with_its_reason(self) -> None:
        def refuse(
            *, payload: dict[str, object], receive: Callable[[dict[str, object]], None], **_: Any
        ) -> None:
            receive(
                {
                    "type": "complete",
                    "binding": nonvalidating_compact_sorted_json_sha256(payload),
                    "refused": "Original storage is referenced by container /backup-agent.",
                }
            )

        with patch.object(native_copy_stream, "run_managed_server_program", side_effect=refuse):
            with self.assertRaisesRegex(ValueError, "container /backup-agent"):
                plan_reset(self.store, Path("/fictional"), self.request())

        self.assertEqual(self.provider_writes, [])

    def test_a_stale_review_is_not_applied(self) -> None:
        plan = plan_reset(self.store, Path("/fictional"), self.request())
        stale = plan.model_copy(update={"observed_at": plan.observed_at - timedelta(minutes=6)})

        with self.assertRaises(ValueError):
            self.apply(stale)

        self.assertEqual(self.provider_writes, [])
        self.assertTrue(self.stack_present)

    def test_a_lane_the_first_release_would_refuse_is_not_erased(self) -> None:
        self.store.write_runtime_environment_record(self.runtime)

        with self.assertRaises(ValueError):
            plan_reset(self.store, Path("/fictional"), self.request())

    def test_a_running_provider_deployment_refuses_the_reset(self) -> None:
        self.history.append({"deploymentId": "running", "status": "running"})
        with self.assertRaises(ValueError):
            plan_reset(self.store, Path("/fictional"), self.request())


class ProductionResetRouteTests(ResettableLaneFixture, unittest.IsolatedAsyncioTestCase):
    async def post(self) -> Any:
        return await request(
            self.app,
            "POST",
            "/v1/odoo-production-reset",
            headers={"Authorization": "Bearer local-operator-token"},
            payload={
                "product": self.profile.product,
                "context": self.context,
                "mode": "dry-run",
                "reason": "Read the starter",
            },
        )

    async def test_only_the_director_agent_or_administrator_can_read_the_reset_plan(self) -> None:
        self.stack_present = False
        with scoped_agent_transport():
            refused = await self.post()
        self.assertEqual(refused.status_code, 403, refused.text)

        allowed = await self.post()
        self.assertEqual(allowed.status_code, 202, allowed.text)
        self.assertEqual(
            allowed.json()["result"]["retired_record_ids"]["backup_gates"], ["starter-gate"]
        )


if __name__ == "__main__":
    unittest.main()
