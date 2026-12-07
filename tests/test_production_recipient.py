"""A production recipient is additive, private and recoverable after every failure."""

from collections.abc import Callable
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
import unittest
from unittest.mock import patch

from control_plane import http_error_evidence
from control_plane.contracts.deploy_target import ProviderTargetRecord
from control_plane.contracts.dokploy_target_id_record import DokployTargetIdRecord
from control_plane.contracts.dokploy_target_record import DokployTargetRecord
from control_plane.contracts.product_profile_record import LaunchplaneProductProfileRecord
from control_plane.contracts.production_recipient import (
    ProductionRecipientRequest,
    RecipientServiceLimits,
)
from control_plane.contracts.runtime_identity import COMPOSE_IMAGE_REFERENCE_ENV_KEYS
from control_plane.production_recipient import (
    ROUTE,
    ProductionRecipientAdapter,
    custody,
    plan,
    qualified_render,
    read_provider_compose,
    runtime_values,
)
from control_plane.provider_operations import run_durable_provider_operation
from control_plane.runtime_environments import SiteRuntimeEnvironment
from control_plane.storage.postgres import PostgresRecordStore
from tests.support.profiles import _generic_site_profile_payload


class ProductionRecipientTests(unittest.TestCase):
    database_url = ""

    def setUp(self) -> None:
        from control_plane.contracts.host_network_capacity import BridgeNetworkCapacity

        self.capacity_read = self.enterContext(
            patch(
                "control_plane.dokploy.network_capacity.read_bridge_network_capacity",
                return_value=BridgeNetworkCapacity(total_slots=16, free_slots=16),
            )
        )
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = PostgresRecordStore(
            database_url=self.database_url or f"sqlite+pysqlite:///{self.root / 'records.db'}"
        )
        self.store.ensure_schema()
        self.addCleanup(self.store.close)
        profile: dict[str, Any] = _generic_site_profile_payload()
        profile["public_website"] = "none"
        for lane in profile["lanes"]:
            lane.update(base_url="", health_url="")
        self.profile = LaunchplaneProductProfileRecord.model_validate(profile)
        self.store.write_product_profile_record(self.profile)
        self.product = self.profile.product
        self.context = next(lane.context for lane in self.profile.lanes if lane.instance == "prod")
        self.old = DokployTargetRecord(
            context=self.context,
            instance="prod",
            target_type="compose",
            target_name="old-production",
            compose_path="compose.yml",
            updated_at="2026-10-15T10:00:00Z",
        )
        self.old_id = DokployTargetIdRecord(
            context=self.context,
            instance="prod",
            target_id="old-recipient",
            updated_at=self.old.updated_at,
        )
        self.old_provider = ProviderTargetRecord.from_dokploy_records(
            target_record=self.old, target_id_record=self.old_id
        )
        self.store.write_dokploy_target_record(self.old)
        self.store.write_dokploy_target_id_record(self.old_id)
        self.store.write_provider_target_record(self.old_provider)
        self.provider: dict[str, dict[str, Any]] = {
            "old-recipient": {
                "composeId": "old-recipient",
                "appName": "old-production",
                "serverId": "old-server",
                "composeFile": "needed old production source",
                "env": "OLD_VALUE=preserve",
            }
        }
        self.effects: list[str] = []
        self.projects: list[dict[str, Any]] = []
        self.values = {
            "DB_VOLUME": "old-database",
            "CONFIG_VOLUME": "old-config",
            "DB_PORT": "3307",
            "HTTP_PORT": "8090",
            "DB_PASSWORD": "managed-fixture-secret",
        }
        self.body = ProductionRecipientRequest(
            context=self.context,
            source_commit="a" * 40,
            destination_server_id="destination-server",
            volume_keys={"database": "DB_VOLUME", "config": "CONFIG_VOLUME"},
            ports={"DB_PORT": 19219, "HTTP_PORT": 19220},
            application_service="web",
            database_service="database",
            service_limits={
                "web": RecipientServiceLimits(cpus=1, memory_bytes=2 * 1024**3),
                "database": RecipientServiceLimits(
                    cpus=1,
                    memory_bytes=2 * 1024**3,
                    command_memory_limits={"--innodb-buffer-pool-size": 512 * 1024**2},
                ),
            },
            reason="Prepare a fresh state recipient while keeping production recoverable.",
        )
        self.document: dict[str, Any] = {
            "services": {
                "web": {
                    "image": "${DOCKER_IMAGE_REFERENCE}",
                    "environment": {"DB_HOST": "database", "DB_PASSWORD": "${DB_PASSWORD}"},
                    "ports": ["${HTTP_PORT}:8000"],
                    "volumes": ["config:/config"],
                    "deploy": {"resources": {"limits": {"cpus": "1", "memory": "2G"}}},
                },
                "database": {
                    "image": "mariadb@sha256:" + "b" * 64,
                    "environment": {"MYSQL_PASSWORD": "${DB_PASSWORD}"},
                    "ports": ["${DB_PORT}:3306"],
                    "volumes": ["database:/var/lib/mysql"],
                    "command": ["--innodb-buffer-pool-size=512M"],
                    "deploy": {"resources": {"limits": {"cpus": "1", "memory": "2G"}}},
                },
            },
            "volumes": {
                "database": {"name": "${DB_VOLUME}"},
                "config": {"name": "${CONFIG_VOLUME}"},
            },
        }
        patches: list[Any] = [
            patch(
                "control_plane.production_recipient.source.read_dokploy_config",
                return_value=("https://provider.invalid", "fixture-token"),
            ),
            patch(
                "control_plane.production_recipient.read_product_compose",
                side_effect=lambda *args: json.dumps(self.document),
            ),
            patch(
                "control_plane.production_recipient.verified_product_image",
                return_value="example/site@sha256:" + "a" * 64,
            ),
            patch(
                "control_plane.production_recipient.runtime_environments.resolve_site_runtime_environment",
                side_effect=lambda **kwargs: SiteRuntimeEnvironment(
                    values=dict(self.values), secret_keys=frozenset({"DB_PASSWORD"})
                ),
            ),
            patch(
                "control_plane.production_recipient.api.fetch_dokploy_target_payload",
                side_effect=lambda **kwargs: deepcopy(self.provider[kwargs["target_id"]]),
            ),
            patch(
                "control_plane.production_recipient.api.fetch_dokploy_projects",
                side_effect=lambda **kwargs: deepcopy(self.projects),
            ),
            patch(
                "control_plane.production_recipient.api.list_deployments_for_target",
                return_value=[],
            ),
            patch(
                "control_plane.production_recipient.api.dokploy_request",
                side_effect=self.provider_write,
            ),
            patch(
                "control_plane.production_recipient.compose.fetch_dokploy_converted_compose_file",
                side_effect=lambda **kwargs: self.provider[kwargs["compose_id"]]["composeFile"],
            ),
            patch(
                "control_plane.production_recipient.inspect_resources",
                side_effect=self.inspect_resources,
            ),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.adapter = ProductionRecipientAdapter(
            self.root,
            self.store,
            self.product,
            self.body,
            "admin:fixture",
            "fixture-scope",
            "launchplane_req_fixture",
            "original-key",
        )
        record = self.adapter.current()
        self.body = self.body.model_copy(
            update={"mode": "apply", "reviewed_plan_sha256": record.plan_sha256}
        )
        self.adapter.request = self.body

    def provider_write(self, **kwargs: Any) -> Any:
        path, body = kwargs["path"], kwargs["payload"]
        self.effects.append(path)
        if path == "/api/project.create":
            self.projects.append(
                {"name": body["name"], "projectId": "new-project", "environments": []}
            )
            return {"project": {"projectId": "new-project"}}
        if path == "/api/environment.create":
            self.projects[0]["environments"].append(
                {"name": body["name"], "environmentId": "new-environment", "compose": []}
            )
            return {"environmentId": "new-environment"}
        if path == "/api/compose.create":
            compose_id = "next-recipient" if "new-recipient" in self.provider else "new-recipient"
            self.projects[0]["environments"][0]["compose"].append(
                {"name": body["name"], "composeId": compose_id}
            )
            self.provider[compose_id] = {
                "composeId": compose_id,
                "environmentId": body["environmentId"],
                "appName": body["appName"],
                "serverId": body["serverId"],
                "composeType": "docker-compose",
                "createEnvFile": True,
                "command": None,
                "randomize": False,
            }
            return {"composeId": compose_id}
        if path == "/api/compose.update":
            self.assertIn(body["composeId"], {"new-recipient", "next-recipient"})
            self.provider[body["composeId"]].update(body)
            return self.provider[body["composeId"]]
        self.fail(f"Unexpected provider effect {path}")

    def inspect_resources(
        self, root: Path, record: Any, *, prepare: bool, checkpoint: Any, materialize: bool = False
    ) -> None:
        checkpoint("prepare_resources" if prepare else "inspect_resources")
        self.assertNotIn("old-database", record.volumes.values())
        self.assertNotIn("old-config", record.volumes.values())

    def run_operation(self, key: str = "original-key") -> Any:
        self.adapter.original_key = key
        return run_durable_provider_operation(
            store=self.store,
            scope="fixture-scope",
            route_path=ROUTE.format(product=self.product),
            idempotency_key=key,
            request_fingerprint="b" * 64,
            lease_owner="fixture-worker",
            response_trace_id="launchplane_req_fixture",
            adapter=self.adapter,
        )

    def assert_old_preserved(self) -> None:
        self.assertEqual(
            self.store.read_dokploy_target_record(context_name=self.context, instance_name="prod"),
            self.old,
        )
        self.assertEqual(
            self.store.read_dokploy_target_id_record(
                context_name=self.context, instance_name="prod"
            ),
            self.old_id,
        )
        self.assertEqual(
            self.store.read_provider_target_record(context_name=self.context, instance_name="prod"),
            self.old_provider,
        )
        self.assertEqual(
            self.provider["old-recipient"]["composeFile"], "needed old production source"
        )
        self.assertEqual(self.provider["old-recipient"]["env"], "OLD_VALUE=preserve")
        self.assertEqual(self.store.list_product_reconcile_requests(), ())

    def test_capacity_refusal_leaves_no_custody_and_original_key_can_continue(self) -> None:
        from control_plane.contracts.host_network_capacity import BridgeNetworkCapacity
        from control_plane.dokploy.network_capacity import (
            BRIDGE_NETWORK_CAPACITY_MARGIN,
            BridgeNetworkCapacityRefused,
        )

        for free in (0, BRIDGE_NETWORK_CAPACITY_MARGIN):
            self.capacity_read.return_value = BridgeNetworkCapacity(total_slots=16, free_slots=free)
            with self.subTest(free=free), self.assertRaises(BridgeNetworkCapacityRefused):
                self.run_operation()
            self.assertEqual(self.effects, [])
            self.assertIsNone(custody(self.store, self.product, self.context))
        self.capacity_read.return_value = BridgeNetworkCapacity(
            total_slots=16, free_slots=1 + BRIDGE_NETWORK_CAPACITY_MARGIN
        )
        self.assertEqual(self.run_operation().response_status_code, 202)
        self.assertEqual(
            self.capacity_read.call_args.kwargs["server_id"], self.body.destination_server_id
        )

    def test_preparation_replay_readback_preserve_old_and_never_deploy_or_delete(self) -> None:
        first = self.run_operation()
        self.assertEqual(first.response_status_code, 202, first)
        effects = list(self.effects)
        self.assertEqual(self.run_operation().response_status_code, 202)
        self.assertEqual(self.effects, effects)
        saved = custody(self.store, self.product, self.context)
        assert saved is not None
        self.adapter.verify(saved)
        from control_plane.dokploy import api

        provider = self.provider[saved.target_id]
        original_environment = str(provider["env"])
        values = api.parse_dokploy_env_text(original_environment)
        for key in COMPOSE_IMAGE_REFERENCE_ENV_KEYS:
            values.pop(key, None)
            provider["env"] = api.serialize_dokploy_env_text(values)
            self.adapter.verify(saved)
        provider["env"] = original_environment
        self.assertTrue(saved.qualified_at)
        output = json.dumps(plan(saved))
        self.assertNotIn(self.values["DB_PASSWORD"], output)
        self.assert_old_preserved()

    def test_canonical_image_placeholders_share_the_verified_artifact(self) -> None:
        for key in COMPOSE_IMAGE_REFERENCE_ENV_KEYS:
            with self.subTest(image_key=key):
                self.document["services"]["web"]["image"] = "${" + key + "}"
                record = self.adapter.current()
                rendered = qualified_render(record, runtime_values(self.store, self.root, record))
                self.assertEqual(rendered["services"]["web"]["image"], record.image_reference)

    def test_unencodable_input_retains_prior_fences_without_configure_checkpoint(self) -> None:
        from control_plane.dokploy import api

        self.values["APP_SETTING"] = "fixture\x00value"
        effects: list[str] = []
        checkpoint = self.store.checkpoint_mutation_provider_effect

        def record_checkpoint(**kwargs: Any) -> Any:
            effects.append(kwargs["effect_phase"])
            return checkpoint(**kwargs)

        with (
            patch.object(
                self.store, "checkpoint_mutation_provider_effect", side_effect=record_checkpoint
            ),
            patch.object(
                api, "serialize_dokploy_env_text", wraps=api.serialize_dokploy_env_text
            ) as render,
        ):
            result = self.run_operation()
        self.assertEqual(result.response_status_code, 409)
        self.assertTrue(
            any(
                call.args[0].get("APP_SETTING") == "fixture\x00value"
                for call in render.call_args_list
            )
        )
        self.assertNotIn("configure_recipient", effects)
        self.assertTrue(effects)
        self.assertIn("/api/compose.create", self.effects)
        self.assertNotIn("/api/compose.update", self.effects)
        self.assertTrue(self.store.list_held_provider_target_reservations())
        self.assert_old_preserved()

    def test_unknown_create_retains_custody_and_refuses_new_keys_without_redispatch(self) -> None:
        real_write = self.provider_write

        def lose_reply(**kwargs: Any) -> Any:
            result = real_write(**kwargs)
            if kwargs["path"] == "/api/compose.create":
                raise OSError("reply lost after creating recipient")
            return result

        with patch(
            "control_plane.production_recipient.api.dokploy_request", side_effect=lose_reply
        ):
            self.assertEqual(self.run_operation().response_status_code, 409)
        effects = list(self.effects)
        with patch(
            "control_plane.production_recipient.api.fetch_dokploy_projects",
            side_effect=OSError("inventory unavailable"),
        ):
            self.assertEqual(self.run_operation().response_status_code, 409)
            self.assertEqual(self.run_operation("another-key").response_status_code, 409)
        self.assertEqual(self.effects, effects)
        self.adapter.request = self.body.model_copy(
            update={"reason": "Changed intent after unknown effect"}
        )
        with self.assertRaises(ValueError):
            self.adapter.current()
        self.assertIsNotNone(custody(self.store, self.product, self.context))
        self.assertIn("new-recipient", self.provider)
        self.assert_old_preserved()

    def test_lost_configuration_reply_adopts_matching_actual_readback_only(self) -> None:
        def lose_reply(**kwargs: Any) -> Any:
            result = self.provider_write(**kwargs)
            if kwargs["path"] == "/api/compose.update":
                raise OSError("reply lost after configuration")
            return result

        with patch(
            "control_plane.production_recipient.api.dokploy_request", side_effect=lose_reply
        ):
            self.assertEqual(self.run_operation().response_status_code, 409)
        effects = list(self.effects)
        before = custody(self.store, self.product, self.context)
        with (
            patch("control_plane.production_recipient.inspect_resources") as host_check,
            patch.object(self.store, "write_production_recipient") as custody_write,
        ):
            for _ in range(2):
                observation = self.adapter.observe(
                    "unused", "configure_recipient", self.body.reviewed_plan_sha256
                )
                self.assertEqual(observation.outcome, "absent")
                self.assertTrue(observation.retry_safe)
            host_check.assert_not_called()
            custody_write.assert_not_called()
        self.assertEqual(custody(self.store, self.product, self.context), before)
        self.assertEqual(self.run_operation().response_status_code, 202)
        self.assertEqual(self.effects, effects)
        self.assert_old_preserved()

    def test_configured_recipient_without_materialized_source_continues_original_key(self) -> None:
        materialized: dict[str, str] = {}

        def prepare_source(
            root: Path, record: Any, *, prepare: bool, checkpoint: Any, materialize: bool = False
        ) -> None:
            self.inspect_resources(root, record, prepare=prepare, checkpoint=checkpoint)
            document = json.loads(record.compose_source)
            for volume in document["volumes"].values():
                volume["external"] = True
            if materialize:
                self.assertFalse(prepare)
                materialized[record.target_id] = json.dumps(document)

        with patch(
            "control_plane.production_recipient.compose.fetch_dokploy_converted_compose_file",
            side_effect=lambda **kwargs: materialized.get(kwargs["compose_id"], "null"),
        ):
            self.assertEqual(self.run_operation().response_status_code, 409)
            effects = list(self.effects)
            with patch(
                "control_plane.production_recipient.inspect_resources", side_effect=prepare_source
            ):
                self.assertEqual(self.run_operation().response_status_code, 202)
        self.assertEqual(self.effects, effects)
        saved = custody(self.store, self.product, self.context)
        assert saved is not None
        self.assertTrue(saved.qualified_at)
        self.assert_old_preserved()

    def test_changed_authority_or_review_never_creates_recipient(self) -> None:
        changed = self.profile.model_copy(update={"updated_at": "2026-10-15T11:00:00Z"})
        self.store.write_product_profile_record(changed)
        with self.assertRaises(ValueError):
            self.run_operation()
        self.assertEqual(self.effects, [])
        self.assert_old_preserved()

    def test_provider_render_drift_never_qualifies_and_old_binding_survives(self) -> None:
        def wrong_render(**kwargs: Any) -> str:
            document = json.loads(self.provider[kwargs["compose_id"]]["composeFile"])
            document["networks"] = {"dokploy-network": {"external": True}}
            document["services"]["database"]["deploy"]["resources"]["limits"]["cpus"] = "8"
            return json.dumps(document)

        with (
            patch(
                "control_plane.production_recipient.compose.fetch_dokploy_converted_compose_file",
                side_effect=wrong_render,
            ),
            self.assertLogs(http_error_evidence.__name__, level="WARNING") as logs,
        ):
            self.assertEqual(self.run_operation().response_status_code, 409)
            effects = list(self.effects)
            apply_logs = list(logs.records)
            logs.records.clear()
            with patch("control_plane.production_recipient.inspect_resources") as host_check:
                self.assertEqual(self.run_operation().response_status_code, 409)
            host_check.assert_not_called()
            self.assertEqual(self.effects, effects)
        self.assertTrue(apply_logs)
        self.assertTrue(logs.records)
        for entry in [*apply_logs, *logs.records]:
            evidence = json.loads(entry.getMessage())
            self.assertEqual(evidence["trace_id"], self.adapter.trace_id)
            self.assertTrue(evidence["sites"])
            self.assertNotIn(self.values["DB_PASSWORD"], entry.getMessage())
        saved = custody(self.store, self.product, self.context)
        assert saved is not None
        self.assertFalse(saved.qualified_at)
        self.assert_old_preserved()

    def converted_with_unused_provider_network(self, **kwargs: Any) -> str:
        document = json.loads(self.provider[kwargs["compose_id"]]["composeFile"])
        document.setdefault("networks", {})["dokploy-network"] = {"external": True}
        return json.dumps(document)

    def test_unused_provider_network_allows_original_key_reconciliation(self) -> None:
        with patch.object(self.adapter, "verify", side_effect=ValueError("render unavailable")):
            self.assertEqual(self.run_operation().response_status_code, 409)
        effects = list(self.effects)

        with patch(
            "control_plane.production_recipient.compose.fetch_dokploy_converted_compose_file",
            side_effect=self.converted_with_unused_provider_network,
        ):
            self.assertEqual(self.run_operation().response_status_code, 202)
        saved = custody(self.store, self.product, self.context)
        assert saved is not None
        self.assertTrue(saved.qualified_at)
        self.assertEqual(self.effects, effects)
        self.assert_old_preserved()

    def test_unused_provider_network_matches_empty_source_networks(self) -> None:
        self.document["networks"] = {}
        self.adapter.request = self.body.model_copy(
            update={"reviewed_plan_sha256": self.adapter.current().plan_sha256}
        )
        with patch(
            "control_plane.production_recipient.compose.fetch_dokploy_converted_compose_file",
            side_effect=self.converted_with_unused_provider_network,
        ):
            self.assertEqual(self.run_operation().response_status_code, 202)
        self.assert_old_preserved()

    def test_attached_or_changed_provider_network_refuses_verification(self) -> None:
        self.assertEqual(self.run_operation().response_status_code, 202)
        saved = custody(self.store, self.product, self.context)
        assert saved is not None
        for networks, attachment in (
            ({"dokploy-network": {"external": True}}, ["dokploy-network"]),
            ({"dokploy-network": {"external": True}}, {"dokploy-network": {}}),
            (
                {"dokploy-network": {"external": True}},
                ["${RECIPIENT_NET:-dokploy-network}"],
            ),
            ({"dokploy-network": {"external": True, "name": "foreign-network"}}, None),
            ({"dokploy-network": {"external": 1}}, None),
            ({"foreign-network": {"external": True}}, None),
        ):
            with self.subTest(networks=networks, attachment=attachment):
                document = json.loads(self.provider[saved.target_id]["composeFile"])
                document["networks"] = networks
                if attachment is not None:
                    document["services"]["web"]["networks"] = attachment
                with (
                    patch(
                        "control_plane.production_recipient.compose.fetch_dokploy_converted_compose_file",
                        return_value=json.dumps(document),
                    ),
                    self.assertRaises(ValueError),
                ):
                    self.adapter.verify(saved)
        self.assert_old_preserved()

    def test_provider_network_is_not_normalized_for_declared_source_networks(self) -> None:
        self.document["networks"] = {"backend": {"internal": True}}
        self.document["services"]["web"]["networks"] = ["backend"]
        self.adapter.request = self.body.model_copy(
            update={"reviewed_plan_sha256": self.adapter.current().plan_sha256}
        )
        with patch(
            "control_plane.production_recipient.compose.fetch_dokploy_converted_compose_file",
            side_effect=self.converted_with_unused_provider_network,
        ):
            self.assertEqual(self.run_operation().response_status_code, 409)
        self.assert_old_preserved()

    def test_interpolated_source_network_cannot_join_provider_network(self) -> None:
        self.document["services"]["web"]["networks"] = ["${RECIPIENT_NET:-dokploy-network}"]
        self.adapter.request = self.body.model_copy(
            update={"reviewed_plan_sha256": self.adapter.current().plan_sha256}
        )
        with patch(
            "control_plane.production_recipient.compose.fetch_dokploy_converted_compose_file",
            side_effect=self.converted_with_unused_provider_network,
        ):
            self.assertEqual(self.run_operation().response_status_code, 409)
        self.assert_old_preserved()

    def test_storage_alias_ports_missing_limits_buffer_pool_or_mutable_app_image_refuse(
        self,
    ) -> None:
        mutations: list[Callable[[Any], None]] = [
            lambda doc: doc["volumes"]["database"].update(name="old-database"),
            lambda doc: doc["services"]["web"].update(ports=["3307:8000"]),
            lambda doc: doc["services"]["web"].pop("deploy"),
            lambda doc: doc["services"]["database"].update(
                command=["--innodb-buffer-pool-size=2G"]
            ),
            lambda doc: doc["services"]["web"].update(image="example/site:latest"),
            lambda doc: doc["services"]["web"].update(privileged=True),
            lambda doc: doc.update(networks={"shared": {"external": True}}),
        ]
        record = self.adapter.current()
        values = {
            **self.values,
            "DB_VOLUME": record.volumes["database"],
            "CONFIG_VOLUME": record.volumes["config"],
            "DB_PORT": "19219",
            "HTTP_PORT": "19220",
            "DOCKER_IMAGE_REFERENCE": record.image_reference,
        }
        for mutate in mutations:
            document = deepcopy(self.document)
            mutate(document)
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                qualified_render(
                    record.model_copy(update={"compose_source": json.dumps(document)}), values
                )
        self.assert_old_preserved()

    def test_custody_cas_and_recovery_identities_are_immutable(self) -> None:
        self.assertEqual(self.run_operation().response_status_code, 202)
        record = custody(self.store, self.product, self.context)
        assert record is not None
        for replacement in (
            record.model_copy(update={"target_id": "another-target"}),
            record.model_copy(update={"original_key": "another-key"}),
            record.model_copy(update={"authority_snapshot": {}}),
        ):
            with self.assertRaises(ValueError):
                self.store.write_production_recipient(
                    expected=record.model_dump(mode="json"),
                    replacement=replacement.model_dump(mode="json"),
                )
        with self.assertRaises(ValueError):
            self.store.write_production_recipient(
                expected=None, replacement=record.model_dump(mode="json")
            )
        self.assert_old_preserved()

    def test_failure_before_first_provider_checkpoint_can_retry_original_key(self) -> None:
        original = self.adapter.require_unchanged
        failed = False

        def refuse_once(record: Any) -> None:
            nonlocal failed
            original(record)
            if not failed and record.phase == "create_project":
                failed = True
                raise OSError("transient pre-effect read failure")

        with patch.object(self.adapter, "require_unchanged", side_effect=refuse_once):
            with self.assertRaises(ValueError):
                self.run_operation()
        self.assertTrue(failed)
        self.assertEqual(self.effects, [])
        self.assertEqual(self.run_operation().response_status_code, 202)
        self.assertEqual(self.effects.count("/api/compose.create"), 1)
        self.assert_old_preserved()

    def test_observed_create_is_adopted_under_original_key_without_recreation(self) -> None:
        def lose_reply(**kwargs: Any) -> Any:
            result = self.provider_write(**kwargs)
            if kwargs["path"] == "/api/compose.create":
                raise OSError("reply lost after actual creation")
            return result

        with patch(
            "control_plane.production_recipient.api.dokploy_request", side_effect=lose_reply
        ):
            self.assertEqual(self.run_operation().response_status_code, 409)
        self.assertEqual(self.run_operation().response_status_code, 202)
        self.assertEqual(self.effects.count("/api/compose.create"), 1)
        self.assert_old_preserved()

    def test_transient_read_on_reacquired_attempt_retains_the_original_create_fence(self) -> None:
        def lose_reply(**kwargs: Any) -> Any:
            result = self.provider_write(**kwargs)
            if kwargs["path"] == "/api/compose.create":
                raise OSError("lost create reply")
            return result

        with patch(
            "control_plane.production_recipient.api.dokploy_request", side_effect=lose_reply
        ):
            self.assertEqual(self.run_operation().response_status_code, 409)
        with patch.object(self.adapter, "current", side_effect=OSError("transient retry read")):
            self.assertEqual(self.run_operation().response_status_code, 409)
        retained = self.store.read_idempotency_record(
            scope=self.adapter.scope,
            route_path=ROUTE.format(product=self.product),
            idempotency_key=self.adapter.original_key,
        )
        assert retained is not None
        self.assertEqual(retained.state, "reconcile_required")
        self.assertEqual(self.run_operation().response_status_code, 202)
        self.assertEqual(self.effects.count("/api/compose.create"), 1)
        self.assert_old_preserved()

    def test_zero_effect_drift_can_replan_with_retained_history_and_a_new_key(self) -> None:
        original = self.adapter.require_unchanged

        def drift_before_effect(record: Any) -> None:
            if record.phase == "create_project":
                self.store.write_product_profile_record(
                    self.profile.model_copy(
                        update={"updated_at": self.profile.updated_at + "-changed"}
                    )
                )
            original(record)

        with patch.object(self.adapter, "require_unchanged", side_effect=drift_before_effect):
            with self.assertRaises(ValueError):
                self.run_operation()
        prior = custody(self.store, self.product, self.context)
        assert prior is not None
        self.assertFalse(self.effects)
        with self.assertRaises(ValueError):
            self.adapter.current()
        self.adapter.original_key = "reviewed-correction-key"
        self.adapter.request = self.body.model_copy(update={"reason": "Corrected reviewed intent"})
        replacement = self.adapter.current()
        self.adapter.request = self.adapter.request.model_copy(
            update={"reviewed_plan_sha256": replacement.plan_sha256}
        )
        self.body = self.adapter.request
        self.assertEqual(self.run_operation("reviewed-correction-key").response_status_code, 202)
        current = custody(self.store, self.product, self.context)
        assert current is not None
        self.assertEqual(
            current.prior_attempts, [prior.model_dump(mode="json", exclude={"prior_attempts"})]
        )
        self.assertEqual(current.supersedes_plan_sha256, prior.plan_sha256)
        self.assertEqual(self.effects.count("/api/compose.create"), 1)
        self.assert_old_preserved()

    def replace_custody(self, record: Any) -> None:
        from control_plane.storage.postgres import LaunchplaneProductionRecipientRow

        with self.store._session_factory() as session, session.begin():
            row = session.get(LaunchplaneProductionRecipientRow, (self.product, self.context))
            assert row is not None
            row.payload = record.model_dump(mode="json")

    def unsettled_inverse(self, published: Any) -> None:
        from control_plane.contracts.idempotency_record import LaunchplaneIdempotencyRecord
        from control_plane.workflows.generic_web_deploy_provider import (
            generic_web_provider_target_key,
        )

        uncertain = LaunchplaneIdempotencyRecord(
            record_id="uncertain-inverse",
            scope="fixture-scope",
            route_path=ROUTE.format(product=self.product) + "/inverse",
            idempotency_key="inverse-key",
            request_fingerprint="c" * 64,
            state="running",
            lease_owner="fixture-worker",
            lease_expires_at="2099-01-01T00:00:00Z",
            created_at="2026-12-06T00:00:00Z",
            updated_at="2026-12-06T00:00:00Z",
            reconciliation_key=published.plan_sha256,
            provider_target_key=generic_web_provider_target_key(
                provider_id="dokploy",
                context=self.context,
                instance="prod",
                target_type="compose",
                target_id=published.target_id,
            ),
        )
        with self.store._session_factory() as session, session.begin():
            session.add(self.store._idempotency_row(uncertain))

    def publish_first_move(self) -> Any:
        """Record the first move as published, serving from its recipient."""
        self.assertEqual(self.run_operation().response_status_code, 202)
        prepared = custody(self.store, self.product, self.context)
        assert prepared is not None
        self.projects.clear()
        published = prepared.model_copy(
            update={
                "phase": "published",
                "publication": {"published_at": "2026-10-29T10:24:56Z"},
                # Real published generations are usually reached through continuation.
                "continuation": {"original_key": prepared.original_key},
            }
        )
        self.replace_custody(published)
        self.release_owner: Any = None
        self.enterContext(
            patch(
                "control_plane.client_release.native_release_recipient",
                side_effect=lambda *args, **kwargs: self.release_owner,
            )
        )
        serving = self.old_id.model_copy(
            update={"target_id": "new-recipient", "updated_at": "2026-10-29T10:24:56Z"}
        )
        self.store.write_dokploy_target_id_record(serving)
        self.store.write_provider_target_record(
            ProviderTargetRecord.from_dokploy_records(
                target_record=self.old, target_id_record=serving
            )
        )
        self.adapter.original_key = "next-move-key"
        self.adapter.request = self.body.model_copy(
            update={
                "mode": "dry-run",
                "reviewed_plan_sha256": "",
                "destination_server_id": "next-server",
                "reason": "Move the published product to its own server.",
            }
        )
        return published

    def retire_old_placement(self) -> None:
        from control_plane.dokploy import api

        retired = self.provider.pop("old-recipient")

        def read(**kwargs: Any) -> Any:
            if kwargs["target_id"] == retired["composeId"]:
                raise api.DokployRequestFailed(
                    method="GET", path="/api/compose.one", detail="Not found", status_code=404
                )
            return deepcopy(self.provider[kwargs["target_id"]])

        self.enterContext(
            patch(
                "control_plane.production_recipient.api.fetch_dokploy_target_payload",
                side_effect=read,
            )
        )

    def test_published_move_with_retired_old_placement_admits_a_new_move(self) -> None:
        published = self.publish_first_move()
        witness = {
            "record_id": "testing-pause",
            "request": {
                "action": "pause",
                "binding_id": "testing",
                "preparation_plan_sha256": published.plan_sha256,
            },
        }
        published = published.model_copy(update={"writer_custody": [witness]})
        self.replace_custody(published)
        self.retire_old_placement()
        replacement = self.adapter.current()
        self.assertEqual(replacement.retained_target_id.target_id, "new-recipient")
        self.assertEqual(replacement.supersedes_plan_sha256, published.plan_sha256)
        self.assertNotEqual(replacement.namespace, published.namespace)
        reviewed = self.adapter.request.model_copy(
            update={"mode": "apply", "reviewed_plan_sha256": replacement.plan_sha256}
        )
        # A refused stale apply is pre-effect and cannot strand the later move.
        self.adapter.request = reviewed.model_copy(update={"reviewed_plan_sha256": "f" * 64})
        with self.assertRaisesRegex(ValueError, "refused before provider effects"):
            self.run_operation("stale-key")
        self.adapter.request = reviewed
        original = self.adapter.require_unchanged

        def transient_read(record: Any) -> None:
            if record.phase == "create_project":
                raise OSError("transient provider read")
            original(record)

        with patch.object(self.adapter, "require_unchanged", side_effect=transient_read):
            with self.assertRaisesRegex(ValueError, "refused before provider effects"):
                self.run_operation("interrupted-key")
        interrupted = custody(self.store, self.product, self.context)
        assert interrupted is not None
        self.assertEqual(interrupted.writer_custody, [witness])
        self.adapter.request = self.adapter.request.model_copy(
            update={"mode": "dry-run", "reviewed_plan_sha256": "", "reason": "Replan the move."}
        )
        self.adapter.original_key = "next-move-key"
        replacement = self.adapter.current()
        reviewed = self.adapter.request.model_copy(
            update={"mode": "apply", "reviewed_plan_sha256": replacement.plan_sha256}
        )
        self.adapter.request = reviewed
        self.assertEqual(self.adapter.execution_key(), "next-move-key")
        self.assertEqual(self.run_operation("next-move-key").response_status_code, 202)
        current = custody(self.store, self.product, self.context)
        assert current is not None
        self.assertTrue(current.qualified_at)
        self.assertEqual(
            current.prior_attempts[-2],
            published.model_dump(mode="json", exclude={"prior_attempts"}),
        )
        self.assertEqual(
            current.prior_attempts[-1],
            interrupted.model_dump(mode="json", exclude={"prior_attempts"}),
        )
        self.assertEqual(current.target_id, "next-recipient")
        self.assertEqual(current.writer_custody, [witness])
        self.assertEqual(self.effects.count("/api/compose.create"), 2)

    def test_published_move_refuses_a_new_move_while_it_still_owes_anything(self) -> None:
        published = self.publish_first_move()
        with self.assertRaisesRegex(ValueError, "old placement still exists"):
            self.adapter.current()
        self.retire_old_placement()
        self.release_owner = published
        with self.assertRaisesRegex(ValueError, "publishing release still owns"):
            self.adapter.current()
        self.release_owner = None
        self.unsettled_inverse(published)
        with self.assertRaisesRegex(ValueError, "still unsettled"):
            self.adapter.current()
        self.assertEqual(custody(self.store, self.product, self.context), published)

    def test_store_rechecks_publication_operations_when_superseding(self) -> None:
        published = self.publish_first_move()
        self.retire_old_placement()
        replacement = self.adapter.current()
        self.unsettled_inverse(published)
        with self.assertRaisesRegex(ValueError, "Only proven pre-effect custody"):
            self.store.write_production_recipient(
                expected=published.model_dump(mode="json"),
                replacement=replacement.model_dump(mode="json"),
                retired_publication=True,
            )
        self.assertEqual(custody(self.store, self.product, self.context), published)

    def test_command_memory_aliases_and_separate_values_cannot_override_the_bound(self) -> None:
        record = self.adapter.current()
        from control_plane.production_recipient import runtime_values

        values = runtime_values(self.store, self.root, record)
        for arguments in (
            ["--innodb_buffer_pool_size", "512M"],
            ["--innodb-buffer-pool-size=512M", "--innodb_buffer_pool_size=8G"],
            ["--innodb-buffer-pool-size=512M", "--innodb_buffer_pool_size", "8G"],
            ["--innodb_buffer_pool_size=8G"],
            ["--innodb-buffer-pool-size=512M", "--loose-innodb_buffer_pool_size=8G"],
            ["--innodb-buffer-pool-size=512M", "--maximum-innodb_buffer_pool_size=8G"],
            ["--innodb-buffer-pool-size=512M", "--defaults-extra-file=/config/my.cnf"],
            [
                "sh",
                "-c",
                "exec docker-entrypoint.sh mariadbd --innodb-buffer-pool-size=8G",
                "--innodb-buffer-pool-size=512M",
            ],
        ):
            with self.subTest(arguments=arguments):
                document = deepcopy(self.document)
                document["services"]["database"]["command"] = arguments
                changed = record.model_copy(update={"compose_source": json.dumps(document)})
                if arguments == ["--innodb_buffer_pool_size", "512M"]:
                    qualified_render(changed, values)
                else:
                    with self.assertRaises(ValueError):
                        qualified_render(changed, values)
        document = deepcopy(self.document)
        document["services"]["database"]["entrypoint"] = [
            "mariadbd",
            "--innodb-buffer-pool-size=8G",
        ]
        with self.assertRaises(ValueError):
            qualified_render(
                record.model_copy(update={"compose_source": json.dumps(document)}), values
            )

    def test_provider_status_observations_do_not_change_binding_authority(self) -> None:
        original = self.provider_write

        def change_status(**kwargs: Any) -> Any:
            result = original(**kwargs)
            self.provider["old-recipient"].update(
                composeStatus="running", deployments=[{"status": "done"}]
            )
            return result

        with patch(
            "control_plane.production_recipient.api.dokploy_request", side_effect=change_status
        ):
            self.assertEqual(self.run_operation().response_status_code, 202)
        record = custody(self.store, self.product, self.context)
        assert record is not None
        self.adapter.verify(record)
        self.assert_old_preserved()

    def test_authority_drift_after_create_does_not_lose_provider_identity(self) -> None:
        original = self.provider_write

        def change_authority(**kwargs: Any) -> Any:
            result = original(**kwargs)
            if kwargs["path"] == "/api/compose.create":
                self.store.write_product_profile_record(
                    self.profile.model_copy(update={"updated_at": "2026-10-15T12:00:00Z"})
                )
            return result

        with patch(
            "control_plane.production_recipient.api.dokploy_request", side_effect=change_authority
        ):
            self.assertEqual(self.run_operation().response_status_code, 409)
        record = custody(self.store, self.product, self.context)
        assert record is not None
        self.assertEqual(record.target_id, self.provider["new-recipient"]["composeId"])
        self.assertFalse(record.qualified_at)
        self.assert_old_preserved()

    def test_managed_old_database_endpoint_is_refused_and_local_url_is_supported(self) -> None:
        record = self.adapter.current()
        values = {
            **self.values,
            "DB_VOLUME": record.volumes["database"],
            "CONFIG_VOLUME": record.volumes["config"],
            "DB_PORT": "19219",
            "HTTP_PORT": "19220",
            "DOCKER_IMAGE_REFERENCE": record.image_reference,
            "DB_HOST": "old-production.internal",
        }
        document = deepcopy(self.document)
        document["services"]["web"]["environment"]["DB_HOST"] = "${DB_HOST}"
        with self.assertRaises(ValueError):
            qualified_render(
                record.model_copy(update={"compose_source": json.dumps(document)}), values
            )
        document["services"]["web"]["environment"]["DB_HOST"] = "database"
        document["services"]["web"]["environment"]["DATABASE_URL"] = "mysql://database:3306/example"
        qualified_render(record.model_copy(update={"compose_source": json.dumps(document)}), values)


class ProviderComposeReaderTests(unittest.TestCase):
    def test_json_primitives_keep_their_source_semantics(self) -> None:
        document = {
            "services": {
                "web": {
                    "image": "example/site",
                    "command": ["serve", "--title=Shipping \U0001f680"],
                    "environment": {
                        "DISPLAY_NAME": "Shipping \U0001f680",
                        "RATE": 1e-7,
                        "LARGE": 1e20,
                        "COUNT": 3,
                        "EMPTY": None,
                        "ON_WORD": "on",
                        "HEX_LIKE": "0x10",
                    },
                    "init": True,
                    "read_only": False,
                }
            },
            "volumes": {},
        }
        self.assertEqual(read_provider_compose(json.dumps(document)), document)
