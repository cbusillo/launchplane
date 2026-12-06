import base64
import ast
from contextlib import redirect_stdout
import io
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import unittest
from unittest.mock import patch

from control_plane.contracts.dokploy_target_record import DokployTargetRecord
from control_plane.contracts.dokploy_target_id_record import DokployTargetIdRecord
from control_plane.dokploy.native_copy_stream import NativeSourceAuthorizationDenied
from control_plane.dokploy.api import DokployRequestFailed
from websockets.exceptions import WebSocketException
from control_plane.dokploy.compose import ODOO_WEB_CONFIG_PATH, ODOO_WEB_START_COMMAND
from control_plane.odoo_testing_usage import (
    ODOO_RUNTIME_INSPECTION_HOST_PROGRAM,
    inspect_odoo_lane_runtime,
    odoo_runtime_inspection_program,
)


def supported_odoo_argv(database: str = "testing_db") -> list[bytes]:
    """Execute the command builder from the tracked immutable startup artifact."""
    source = Path(__file__).parent / "fixtures/website-settings/legacy_startup.txt"
    tree = ast.parse(source.read_text())
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_build_odoo_command"
    )
    namespace: dict[str, Any] = {
        "StartupSettings": SimpleNamespace,
        "_is_public_runtime": lambda _: True,
        "_database_filter_pattern": lambda name: "^" + re.escape(name) + "$",
    }
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), "exec"), namespace)
    settings = SimpleNamespace(
        config_path=ODOO_WEB_CONFIG_PATH,
        database_name=database,
        database_host="database",
        database_port=5432,
        database_user="fixture",
    )
    return [
        value.encode()
        for value in ["python3", *namespace["_build_odoo_command"](settings, stop_after_init=False)]
    ]


class UsageReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.target = DokployTargetRecord(
            context="fixture",
            instance="testing",
            target_name="fixture-testing",
            updated_at="2026-10-16T00:00:00Z",
        )
        self.target_id = DokployTargetIdRecord(
            context="fixture",
            instance="testing",
            target_id="fixture-target",
            updated_at=self.target.updated_at,
        )
        module = "control_plane.odoo_testing_usage."
        self.enterContext(
            patch(
                module + "source.read_dokploy_config",
                return_value=(
                    "https://provider.invalid",
                    "private-provider-token",
                ),
            )
        )
        self.provider = self.enterContext(patch(module + "api.fetch_dokploy_target_payload"))
        self.provider.return_value = {
            "name": self.target.target_name,
            "appName": "fixture-project",
            "serverId": "remote",
        }
        self.history = self.enterContext(
            patch(module + "api.list_deployments_for_target", return_value=[])
        )
        self.remote = self.enterContext(patch(module + "_read_remote"))

    def read(self, **kwargs: Any) -> Any:
        return inspect_odoo_lane_runtime(
            target=self.target,
            target_id=self.target_id,
            control_plane_root=Path("/fixture"),
            database_url="sqlite+pysqlite://",
            **kwargs,
        )

    def test_preview_read_requires_resource_proof(self) -> None:
        self.target.instance = self.target_id.instance = "pr-7"
        self.provider.return_value["composeFile"] = "services: {database: {image: 'postgres:17'}}"
        spec = {"runtime_identity": {"instance": "pr-7", "context": "fixture"}}
        for qualified in (None, False, True):
            with self.subTest(qualified=qualified):
                frame: dict[str, object] = {
                    "type": "complete",
                }
                if qualified is not None:
                    frame["resources_qualified"] = qualified
                    frame["credential_hashes"] = ["a" * 64]
                self.remote.side_effect = lambda **kw: kw["receive"](frame)
                result = self.read(preview_spec=spec)
                self.assertEqual(
                    self.remote.call_args.kwargs["payload"]["preview_spec"]["database_image"],
                    "postgres:17",
                )
                self.assertEqual(result.usage, "unknown")
                self.assertEqual(result.resources_qualified, qualified is True)

    def test_preview_refuses_if_its_compose_changes_during_inspection(self) -> None:
        self.target.instance = self.target_id.instance = "pr-7"
        previous = {
            **self.provider.return_value,
            "composeFile": "services: {database: {image: 'postgres:17'}}",
        }
        image = f"postgres:17-trixie@sha256:{'d' * 64}"
        changed = {**previous, "composeFile": f"services: {{database: {{image: '{image}'}}}}"}
        self.provider.side_effect = [previous, changed]
        self.remote.side_effect = lambda **kw: kw["receive"](
            {"type": "complete", "resources_qualified": True, "credential_hashes": []}
        )

        result = self.read(preview_spec={})

        self.assertEqual(result.reason_code, "provider_target_changed")
        self.assertFalse(result.resources_qualified)

    def test_preview_refuses_a_floating_nonlegacy_database_image(self) -> None:
        self.target.instance = self.target_id.instance = "pr-7"
        self.provider.return_value["composeFile"] = (
            "services: {database: {image: 'postgres:latest'}}"
        )

        self.assertEqual(self.read(preview_spec={}).reason_code, "provider_target_unavailable")
        self.remote.assert_not_called()

    def test_incomplete_invalid_or_failed_frames_are_unknown(self) -> None:
        for frame in (
            None,
            {"type": "complete"},
            {"type": "complete", "unavailable": True},
            {"type": "complete", "recent_signins": False, "authenticated_sessions": 0},
            {"type": "failed", "recent_signins": False, "authenticated_sessions": False},
        ):
            with self.subTest(frame=frame):
                self.remote.side_effect = lambda **kw: kw["receive"](frame) if frame else None
                self.assertEqual(self.read().usage, "unknown")
        self.remote.side_effect = TimeoutError("private-provider-error")
        self.assertEqual(self.read().usage, "unknown")

    def test_remote_reasons_are_allowlisted_and_cannot_establish_non_use(self) -> None:
        for reason, expected in (
            ("serving_process_absent", "serving_process_absent"),
            ("serving_container_stopped", "serving_container_stopped"),
            ("private-fixture server password", "probe_result_invalid"),
            ("complete", "probe_result_invalid"),
            ("staff_testing_hold", "probe_result_invalid"),
            ("provider_target_changed", "probe_result_invalid"),
            (["private-fixture"], "probe_result_invalid"),
        ):
            with self.subTest(reason=reason):
                self.remote.side_effect = lambda **kw: kw["receive"](
                    {"type": "complete", "unavailable": True, "reason_code": reason}
                )
                result = self.read()
                self.assertEqual(result.usage, "unknown")
                self.assertEqual(result.reason_code, expected)
                self.assertNotIn("private-fixture", json.dumps(result.payload()))

    def test_never_served_candidate_requires_absent_process_and_complete_empty_provider_history(
        self,
    ) -> None:
        self.remote.side_effect = lambda **kw: kw["receive"](
            {"type": "complete", "unavailable": True, "reason_code": "serving_process_absent"}
        )
        result = self.read()
        self.assertTrue(result.never_served_candidate)
        self.assertEqual(result.usage, "unknown")
        self.assertIs(self.history.call_args.kwargs["require_complete"], True)
        self.history.return_value = [{"deploymentId": "earlier-serve"}]
        result = self.read()
        self.assertFalse(result.never_served_candidate)
        self.assertEqual(result.reason_code, "serving_history_present")
        self.history.side_effect = ValueError("incomplete fixture history")
        result = self.read()
        self.assertFalse(result.never_served_candidate)
        self.assertEqual(result.reason_code, "provider_history_unavailable")

    def test_complete_empty_container_inventory_is_only_a_candidate_with_empty_provider_history(
        self,
    ) -> None:
        self.remote.side_effect = lambda **kw: kw["receive"](
            {"type": "complete", "unavailable": True, "reason_code": "serving_container_absent"}
        )
        self.assertTrue(self.read().never_served_candidate)
        self.history.return_value = [{"deploymentId": "served-once"}]
        self.assertFalse(self.read().never_served_candidate)

    def test_configuration_provider_and_transport_failures_report_the_failed_checkpoint(
        self,
    ) -> None:
        module = "control_plane.odoo_testing_usage."
        with patch(module + "source.read_dokploy_config", side_effect=OSError("private-fixture")):
            self.assertEqual(self.read().reason_code, "provider_config_unavailable")
        self.provider.side_effect = OSError("private-fixture")
        self.assertEqual(self.read().reason_code, "provider_target_unavailable")
        self.provider.side_effect = None
        self.remote.side_effect = TimeoutError("private-fixture")
        self.assertEqual(self.read().reason_code, "provider_transport_unavailable")

    def test_denial_is_not_swallowed_or_retried(self) -> None:
        self.remote.side_effect = NativeSourceAuthorizationDenied("fixture denial")
        with self.assertRaises(NativeSourceAuthorizationDenied):
            self.read()
        self.assertEqual(self.remote.call_count, 1)

        self.provider.side_effect = DokployRequestFailed(
            method="GET",
            path="/fixture",
            detail="private-provider-error",
            status_code=403,
        )
        with self.assertRaises(NativeSourceAuthorizationDenied) as caught:
            self.read()
        self.assertNotIn("private-provider-error", str(caught.exception))

    def test_invalid_provider_shapes_and_unmapped_websocket_errors_stay_unknown(self) -> None:
        payloads: tuple[object, ...] = (None, [], "private-provider-payload")
        for payload in payloads:
            with self.subTest(payload=payload):
                self.provider.return_value = payload
                self.assertEqual(self.read().usage, "unknown")
        self.provider.return_value = {
            "name": self.target.target_name,
            "appName": "fixture",
            "serverId": "fixture",
        }
        self.remote.side_effect = WebSocketException("private-websocket-error")
        self.assertEqual(self.read().usage, "unknown")

    def test_production_and_changed_placement_cannot_qualify(self) -> None:
        self.target = self.target.model_copy(update={"instance": "prod"})
        self.assertEqual(self.read().usage, "unknown")
        self.remote.assert_not_called()
        self.target = self.target.model_copy(update={"instance": "testing"})
        first = dict(self.provider.return_value)
        self.provider.side_effect = [first, {**first, "serverId": "another-server"}]
        self.remote.side_effect = lambda **kw: kw["receive"](
            {
                "type": "complete",
            }
        )
        self.assertEqual(self.read().usage, "unknown")


class HostProbeTests(unittest.TestCase):
    def run_probe(
        self,
        *,
        duplicate: bool = False,
        changed: bool = False,
        wrong_context: bool = False,
        custom_command: bool = False,
        stopped: bool = False,
        database_stopped: bool = False,
        restarted: bool = False,
        empty: bool = False,
        inventory_fails: bool = False,
        probe_result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        def container(service: str) -> dict[str, Any]:
            return {
                "Id": service,
                "Config": {
                    "Labels": {
                        "com.docker.compose.project": "fixture",
                        "com.docker.compose.service": service,
                    },
                    "Env": [
                        "PLATFORM_CONTEXT=fixture",
                        "PLATFORM_INSTANCE=testing",
                        "ODOO_DB_HOST=database",
                    ],
                    "Cmd": [
                        "/bin/sh",
                        "-lc",
                        ODOO_WEB_START_COMMAND,
                    ],
                },
                "State": {"Running": True, "StartedAt": "start"},
                "Mounts": [],
                "NetworkSettings": {"Networks": {"private": {}}},
            }

        web, database = container("web"), container("database")
        # An unhealthy container is not proof of non-use and does not block a
        # complete read of its running Odoo process, session store and database.
        web["State"]["Health"] = {"Status": "unhealthy"}
        if stopped:
            web["State"]["Running"] = False
        if database_stopped:
            database["State"]["Running"] = False
        if wrong_context:
            web["Config"]["Env"][0] = "PLATFORM_CONTEXT=other"
        if custom_command:
            web["Config"]["Cmd"] = ["odoo --data-dir=/another-store"]
        calls: list[list[str]] = []

        def run(command: list[str], **kwargs: Any) -> Any:
            calls.append(command)
            if command[1] == "ps":
                if inventory_fails:
                    raise OSError("fixture unreadable inventory")
                first = sum(c[1] == "ps" for c in calls) == 1
                output = (
                    b""
                    if empty and (first or not changed)
                    else b"web database web2"
                    if duplicate
                    else b"web database"
                )
            elif command[1] == "inspect":
                values = [web, database, {**web, "Id": "web2"}] if duplicate else [web, database]
                if changed and len(calls) > 3:
                    web["State"]["StartedAt"] = "restarted"
                if restarted and len(calls) > 3:
                    web["State"]["Running"] = True
                output = json.dumps(values).encode()
            elif command[1] == "exec":
                if stopped:
                    raise AssertionError("A stopped web must not be executed")
                output = json.dumps(
                    probe_result
                    or {
                        "type": "complete",
                    }
                ).encode()
            else:
                raise AssertionError("Unexpected provider mutation")
            return SimpleNamespace(stdout=output)

        payload = base64.b64encode(
            json.dumps(
                {
                    "project": "fixture",
                    "context": "fixture",
                    "container_program": odoo_runtime_inspection_program("testing"),
                }
            ).encode()
        ).decode()
        output = io.StringIO()
        with (
            patch("sys.argv", ["probe", payload, "frame:"]),
            patch("subprocess.run", side_effect=run),
            redirect_stdout(output),
        ):
            exec(ODOO_RUNTIME_INSPECTION_HOST_PROGRAM, {"__name__": "__main__"})
        result = json.loads(output.getvalue().removeprefix("frame:"))
        assert isinstance(result, dict)
        return result

    def test_complete_empty_bootstrap_inventory_is_distinct_from_unavailable_or_changed(
        self,
    ) -> None:
        result = self.run_probe(empty=True)
        self.assertEqual(result["reason_code"], "serving_container_absent")
        self.assertIs(result["unavailable"], True)
        self.assertEqual(
            self.run_probe(empty=True, inventory_fails=True)["reason_code"],
            "container_inventory_unavailable",
        )
        self.assertEqual(self.run_probe(empty=True, changed=True)["reason_code"], "runtime_changed")

    def test_fixed_host_read_collects_without_provider_mutations(self) -> None:
        self.assertEqual(self.run_probe(), {"type": "complete"})

    def test_stopped_web_requires_unchanged_exact_testing_runtime(self) -> None:
        result = self.run_probe(stopped=True)
        self.assertEqual(result["reason_code"], "serving_container_stopped")
        self.assertNotIn("recent_signins", result)
        self.assertNotIn("authenticated_sessions", result)
        scenarios: tuple[dict[str, Any], ...] = (
            {"duplicate": True},
            {"changed": True},
            {"wrong_context": True},
            {"custom_command": True},
            {"database_stopped": True},
            {"restarted": True},
        )
        for changes in scenarios:
            with self.subTest(changes=changes):
                self.assertNotEqual(
                    self.run_probe(stopped=True, **changes)["reason_code"],
                    "serving_container_stopped",
                )

    def test_duplicate_services_and_container_restarts_leave_usage_unknown(self) -> None:
        self.assertTrue(self.run_probe(duplicate=True)["unavailable"])
        self.assertTrue(self.run_probe(changed=True)["unavailable"])
        self.assertTrue(self.run_probe(wrong_context=True)["unavailable"])
        self.assertTrue(self.run_probe(custom_command=True)["unavailable"])

    def test_host_reports_the_actual_failed_checkpoint_without_private_values(self) -> None:
        for options, reason in (
            ({"duplicate": True}, "service_ambiguous_or_stopped"),
            ({"stopped": True}, "serving_container_stopped"),
            ({"changed": True}, "runtime_changed"),
            ({"wrong_context": True}, "testing_identity_mismatch"),
            ({"custom_command": True}, "web_command_unsupported"),
            (
                {
                    "probe_result": {
                        "type": "complete",
                        "unavailable": True,
                        "reason_code": "serving_process_absent",
                    }
                },
                "serving_process_absent",
            ),
        ):
            with self.subTest(options=options):
                result = self.run_probe(**options)
                self.assertTrue(result["unavailable"])
                self.assertEqual(result["reason_code"], reason)
                self.assertNotIn("authenticated_sessions", result)
