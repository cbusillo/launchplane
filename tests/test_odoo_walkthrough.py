from __future__ import annotations

import asyncio
import base64
import io
from contextlib import ExitStack
from dataclasses import replace
import json
import logging
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
import unittest
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ValidationError

from control_plane.contracts.odoo_walkthrough import (
    WALKTHROUGH_ACTION,
    WALKTHROUGH_PLAN_ACTION,
    WALKTHROUGH_ROUTE,
    WALKTHROUGH_RECONCILIATION_REQUIRED,
    OdooWalkthroughRequest,
    WalkthroughStep,
    walkthrough_activity_scope,
    WALKTHROUGH_DISPATCH_SECONDS,
    WALKTHROUGH_READONLY_GROUP,
    WALKTHROUGH_LOGIN_PREFIX,
    WALKTHROUGH_MARKER_PREFIX,
)
from control_plane.contracts.runtime_identity import RuntimeIdentity, runtime_identity_env
from control_plane.contracts.canonical_json import canonical_json_sha256
from control_plane.dokploy.odoo_walkthrough import (
    ACCOUNT_ODOO_PROGRAM,
    ACCOUNT_HOST_PROGRAM,
    TestingRead,
    WALKTHROUGH_JOURNAL_DIRECTORY,
)
from control_plane.http_routes.odoo_walkthrough import (
    WalkthroughDependencies,
    register_walkthrough_route,
    walkthrough_actor,
    walkthrough_fingerprint,
)
from control_plane.http_routes.support import ApiRouteRegistrar
from control_plane.http_app import create_launchplane_fastapi_app
from control_plane.odoo_runtime_reads import (
    OdooRuntimeConnection,
    OdooRuntimeEvidence,
    OdooRuntimeSelection,
)
from control_plane.odoo_walkthrough import (
    WalkthroughPlan,
    WalkthroughPrerequisite,
    WalkthroughPrerequisiteError,
    WALKTHROUGH_SECRET_INTEGRATION,
    walkthrough_secret_name,
    disable_walkthrough_credentials,
)
from control_plane.odoo_testing_restore import TESTING_COPY_COMPLETION_PARAMETER
from control_plane.odoo_walkthrough_browser import ReadonlyBrowserCheckFailed
from control_plane.odoo_connection_isolation import connection_isolation_library
from control_plane.service_auth import (
    AuthorizationTarget,
    LocalOperatorIdentity,
    LaunchplaneIdentity,
    LocalOperatorPolicyRule,
    LaunchplaneAuthzPolicy,
    BearerIdentityConfig,
    GitHubActionsPolicyRule,
)
from tests.test_odoo_connection_isolation import SqliteCursor, seed
from control_plane.storage.postgres import PostgresRecordStore
from control_plane.preview_reservation_recovery import held_preview_reservations
from tests.support.http import request as http_request
from tests.support.auth import StubVerifier, identity as workflow_identity, scoped_agent_transport


def task_request(**changes: Any) -> OdooWalkthroughRequest:
    return OdooWalkthroughRequest.model_validate(
        {
            "product": "example-odoo",
            "context": "example",
            "task_id": "1" * 32,
            "operation": "provision",
            **changes,
        }
    )


class TaskContractTests(unittest.TestCase):
    def test_existing_testing_requests_keep_their_original_idempotency_fingerprint(self) -> None:
        request = task_request()
        original = request.model_dump(
            mode="json", exclude={"read_only", "preview_id", "generation_id"}
        )
        actor = walkthrough_actor(LocalOperatorIdentity(subject="existing", token_label="token"))
        persisted_fingerprint = canonical_json_sha256([actor, original])
        self.assertEqual(walkthrough_fingerprint(actor, request), persisted_fingerprint)

    def test_readonly_identity_requires_exact_preview_and_refuses_business_roles(self) -> None:
        fields = {
            "read_only": True,
            "instance": "example-pr-1",
            "preview_id": "preview-one",
            "generation_id": "generation-one",
            "task_id": canonical_json_sha256("example-odoo")[:32],
        }
        request = task_request(**fields)
        self.assertEqual(request.groups, (WALKTHROUGH_READONLY_GROUP,))
        for change in (
            {"instance": "prod"},
            {"preview_id": ""},
            {"generation_id": ""},
            {"read_only": False},
            {"groups": ("stock.group_stock_user",)},
            {"task_id": canonical_json_sha256("another-product")[:32]},
            {
                "steps": ({"action": "fill", "selector": "input", "value": "TEST x"},),
                "operation": "run",
            },
        ):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                task_request(**(fields | change))

    def test_standing_rule_covers_future_products_only_on_testing_for_the_exact_agent(self) -> None:
        identity = LocalOperatorIdentity(subject="director-fixture", token_label="operator-fixture")
        rule = LocalOperatorPolicyRule(
            subjects=(identity.subject,),
            token_labels=(identity.token_label,),
            instances=("testing",),
            actions=(WALKTHROUGH_ACTION,),
        )
        policy = LaunchplaneAuthzPolicy(schema_version=3, local_operators=(rule,))
        self.assertTrue(
            policy.allows(
                identity=LocalOperatorIdentity(
                    subject=identity.subject, token_label=identity.token_label, director_agent=True
                ),
                action=WALKTHROUGH_PLAN_ACTION,
                product="future-product",
                context="future-context",
                target=AuthorizationTarget(scope="instance", instances=("testing",)),
                inherit_agent_read_role=True,
            )
        )
        for product, context in (("example-odoo", "example"), ("future-product", "future-context")):
            for instance in ("testing", "prod", "stable", "preview-1"):
                with self.subTest(product=product, instance=instance):
                    self.assertEqual(
                        policy.allows(
                            identity=identity,
                            action=WALKTHROUGH_ACTION,
                            product=product,
                            context=context,
                            target=AuthorizationTarget(scope="instance", instances=(instance,)),
                        ),
                        instance == "testing",
                    )
        self.assertFalse(
            policy.allows(
                identity=LocalOperatorIdentity(
                    subject="other-agent", token_label=identity.token_label
                ),
                action=WALKTHROUGH_ACTION,
                product="future-product",
                context="future-context",
                target=AuthorizationTarget(scope="instance", instances=("testing",)),
            )
        )

    def test_only_testing_and_bounded_declarative_browser_input(self) -> None:
        for instance in ("prod", "production", "preview-1", ""):
            with self.subTest(instance=instance), self.assertRaises(ValidationError):
                task_request(instance=instance)
        for value in (
            "https://elsewhere.example/web",
            "//elsewhere/web",
            "/web?password=x",
            "/web/login",
            "/web\\evil",
            "/odoo/../web/database/manager",
            "/odoo/./contacts",
            "/odoo/%2e%2e/web/session/logout",
            "/odoo/%252e%252e/web/session/logout",
        ):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                WalkthroughStep(action="open", value=value)
        for value in ("staff password", "1234"):
            with self.assertRaises(ValidationError):
                WalkthroughStep(action="fill", selector="input", value=value)
        self.assertEqual(WalkthroughStep(action="open", value="/web#action=example").action, "open")
        for group in (
            "base.group_system",
            "base.group_allow_export",
            "base.group_sanitize_override",
            "base.group_no_one",
        ):
            with self.assertRaises(ValidationError):
                task_request(groups=(group,))

    def test_upload_step_is_bounded_csv_text_for_writable_testing_tasks(self) -> None:
        step: dict[str, Any] = {
            "action": "upload",
            "selector": "input[name=ufile]",
            "value": "id,name\nx,Y\n",
        }
        request = task_request(operation="run", steps=(step,))
        self.assertEqual(request.steps[0].value, step["value"])
        for invalid in (
            step | {"selector": ""},
            step | {"value": " \n"},
            step | {"value": "x" * 2001},
            step | {"filename": "module.zip"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                WalkthroughStep(**invalid)
        with self.assertRaises(ValidationError):
            task_request(
                operation="run",
                steps=(step,),
                read_only=True,
                instance="example-pr-1",
                preview_id="preview-one",
                generation_id="generation-one",
                task_id=canonical_json_sha256("example-odoo")[:32],
            )


class TaskRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = PostgresRecordStore(
            database_url="sqlite+pysqlite:///" + str(self.root / "state.db")
        )
        self.store.ensure_schema()
        self.addCleanup(self.store.close)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(
            patch.dict(
                "os.environ",
                {
                    "LAUNCHPLANE_SECRET_KEYS_JSON": json.dumps(
                        {
                            "active_key_id": "test",
                            "keys": {"test": Fernet.generate_key().decode()},
                        }
                    ),
                },
            )
        )
        identity = RuntimeIdentity(
            environment_kind="stable",
            product="example-odoo",
            context="example",
            instance="testing",
            deployment_record_id="deployment-fixture",
            artifact_id="artifact-fixture",
            source_git_ref="b" * 40,
            image_reference="ghcr.io/example/odoo@sha256:" + "c" * 64,
        )
        connection = OdooRuntimeConnection(
            selection=OdooRuntimeSelection(identity, "https://testing.example"),
            evidence=OdooRuntimeEvidence(
                identity=identity,
                target_id="testing-target",
                target_name="testing",
                container_id="d" * 64,
                observed_at="2026-10-15T00:00:00Z",
            ),
            host="https://provider.example",
            token="provider-secret",
            server_id="host-fixture",
            app_name="testing-fixture",
            credentials={"ODOO_DB_NAME": "testing"},
        )
        self.plan = WalkthroughPlan(
            "a" * 64,
            "b" * 64,
            "testing",
            "c" * 64,
            "task-fixture",
            connection,
        )
        self.planner = self.stack.enter_context(
            patch(
                "control_plane.http_routes.odoo_walkthrough.plan_walkthrough",
                return_value=self.plan,
            )
        )
        self.stack.enter_context(
            patch("control_plane.odoo_walkthrough.plan_walkthrough", return_value=self.plan)
        )
        self.stack.enter_context(patch("control_plane.odoo_walkthrough.assert_selection_current"))
        self.account = self.stack.enter_context(
            patch(
                "control_plane.odoo_walkthrough.testing_account_command",
                return_value={"account_id": 17, "status": "pass"},
            )
        )
        self.browser = self.stack.enter_context(
            patch("control_plane.odoo_walkthrough.run_walkthrough_browser", return_value=(0, ()))
        )
        self.finished = self.stack.enter_context(
            patch(
                "control_plane.odoo_walkthrough.testing_account_dispatch_finished",
                return_value=True,
            )
        )
        self.unused = self.stack.enter_context(
            patch(
                "control_plane.odoo_walkthrough.read_testing_task_account",
                return_value=TestingRead.CLEAR,
            )
        )
        self.stack.enter_context(
            patch(
                "control_plane.odoo_walkthrough.read_testing_connection_isolation",
                return_value=TestingRead.CLEAR,
            )
        )
        self.stack.enter_context(
            patch(
                "control_plane.odoo_walkthrough.source.read_dokploy_config",
                return_value=(connection.host, connection.token),
            )
        )
        self.allowed = True
        self.preview_target = False
        self.actions: list[str] = []
        self.app: Any = FastAPI()

        self.identity: LaunchplaneIdentity = LocalOperatorIdentity(
            subject="test-agent", token_label="test-token"
        )

        def read_identity() -> LaunchplaneIdentity:
            return self.identity

        def allows(**arguments: Any) -> bool:
            self.actions.append(arguments["action"])
            if self.preview_target:
                self.assertEqual(arguments["target"].scope, "preview")
                self.assertFalse(arguments["target"].instances)
            else:
                self.assertEqual(arguments["target"].instances, ("testing",))
            return self.allowed

        def error(**arguments: Any) -> HTTPException:
            return HTTPException(
                status_code=arguments["status_code"],
                detail={
                    "trace_id": arguments["trace_id"],
                    "code": arguments["code"],
                    "message": arguments["message"],
                },
            )

        register_walkthrough_route(
            cast(ApiRouteRegistrar, self.app),
            dependencies=WalkthroughDependencies(
                read_identity=read_identity,
                get_record_store=lambda: self.store,
                next_trace_id=lambda: "trace-fixture",
                authorization_allows=allows,
                http_error=error,
                control_plane_root=self.root,
                error_response_model=BaseModel,
            ),
        )

    def invoke(
        self, request: OdooWalkthroughRequest, key: str = "", token: str = ""
    ) -> tuple[int, dict[str, Any]]:
        response = asyncio.run(
            http_request(
                self.app,
                "POST",
                WALKTHROUGH_ROUTE,
                payload=request.model_dump(mode="json"),
                headers={
                    "Idempotency-Key": key,
                    **({"Authorization": "Bearer " + token} if token else {}),
                },
            )
        )
        return response.status_code, response.json()

    def test_preview_secret_and_receipt_are_bound_to_the_exact_preview(self) -> None:
        self.preview_target = True
        self.identity = LocalOperatorIdentity(subject="preview-agent", token_label="preview-token")
        identity = self.plan.connection.selection.identity.model_copy(
            update={
                "instance": "example-pr-1",
                "environment_kind": "preview",
                "preview_id": "preview-one",
                "preview_generation_id": "generation-one",
            }
        )
        self.plan = replace(
            self.plan,
            connection=replace(
                self.plan.connection,
                selection=OdooRuntimeSelection(identity, "https://preview.example"),
            ),
        )
        self.planner.return_value = self.plan
        self.stack.enter_context(
            patch("control_plane.odoo_walkthrough.plan_walkthrough", return_value=self.plan)
        )
        request = task_request(
            read_only=True,
            instance=identity.instance,
            preview_id=identity.preview_id,
            generation_id=identity.preview_generation_id,
            task_id=canonical_json_sha256(identity.product)[:32],
        )
        self.allowed = False
        status, _ = self.invoke(request)
        self.assertEqual(status, 403)
        self.planner.assert_not_called()
        self.account.assert_not_called()
        self.allowed = True
        with patch.object(
            self.store,
            "testing_replacement_execution_lock",
            side_effect=AssertionError("Read-only planning must not take an execution lock"),
        ):
            status, planned = self.invoke(request)
        self.assertEqual(status, 200)
        self.assertEqual(planned["result"]["instance"], identity.instance)
        applied = request.model_copy(
            update={"mode": "apply", "reviewed_plan_sha256": self.plan.digest}
        )
        status, receipt = self.invoke(applied, "preview-provision")
        self.assertEqual(status, 200, receipt)
        self.assertEqual(receipt["result"]["instance"], identity.instance)
        self.assertEqual(receipt["result"]["status"], "pass")
        secret = self.store.find_secret_record(
            scope="context_instance",
            integration=WALKTHROUGH_SECRET_INTEGRATION,
            name=self.plan.secret_name,
            context=identity.context,
            instance=identity.instance,
        )
        self.assertIsNotNone(secret)
        password = self.account.call_args.kwargs["payload"]["password"]
        self.assertNotIn(password, json.dumps(receipt))
        original = self.store.read_idempotency_record(
            scope=walkthrough_activity_scope(identity.product),
            route_path=WALKTHROUGH_ROUTE,
            idempotency_key="preview-provision",
        )
        assert original is not None
        self.assertNotIn(password, json.dumps(self.store.read_original_mutation_intent(original)))
        self.assertTrue(self.account.call_args.kwargs["payload"]["read_only"])
        run = applied.model_copy(update={"operation": "run"})
        self.browser.side_effect = ReadonlyBrowserCheckFailed(1)
        status, failed = self.invoke(run, "preview-observation-failed")
        self.assertEqual((status, failed["result"]["status"]), (200, "fail"))
        self.assertEqual(failed["result"]["steps_passed"], 1)
        native_calls = self.account.call_count
        browser_calls = self.browser.call_count
        status, _ = self.invoke(run, "preview-observation-failed")
        self.assertEqual(status, 200)
        self.assertEqual(self.account.call_count, native_calls)
        self.assertEqual(self.browser.call_count, browser_calls)
        self.browser.side_effect = RuntimeError("Browser interrupted")
        status, _ = self.invoke(run, "preview-run")
        self.assertEqual(status, 409)
        held = held_preview_reservations(self.store, product=identity.product)
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0].idempotency_key, "preview-run")
        self.assertGreater(self.account.call_count, native_calls)
        self.assertGreater(self.browser.call_count, browser_calls)
        native_calls = self.account.call_count
        status, recovered = self.invoke(run, "preview-run")
        self.assertEqual(status, 200, recovered)
        self.assertEqual(recovered["result"]["status"], "unknown")
        self.assertEqual(recovered["result"]["instance"], identity.instance)
        self.assertEqual(self.account.call_count, native_calls)

    def use_real_identity_dependency(
        self, config: BearerIdentityConfig, policy: LaunchplaneAuthzPolicy
    ) -> None:
        self.app = create_launchplane_fastapi_app(
            verifier=StubVerifier(workflow_identity()),
            authz_policy=policy,
            bearer_identity_config=config,
            record_store_factory=lambda: self.store,
            control_plane_root_path=self.root,
        )
        self.planner.side_effect = WalkthroughPrerequisiteError(
            WalkthroughPrerequisite.GENERATION_MISSING
        )

    def readonly_request(self, *, preview: bool, mode: str) -> OdooWalkthroughRequest:
        return task_request(
            read_only=True,
            task_id=canonical_json_sha256("example-odoo")[:32],
            instance="example-pr-1" if preview else "testing",
            preview_id="preview-one" if preview else "",
            generation_id="generation-one" if preview else "",
            mode=mode,
            reviewed_plan_sha256=self.plan.digest if mode == "apply" else "",
        )

    def test_real_operator_dependency_preserves_supported_readonly_paths(self) -> None:
        config = BearerIdentityConfig(
            local_operator_token="fixture-token",
            local_operator_subject="fixture-director",
            local_operator_token_label="fixture",
        )
        self.use_real_identity_dependency(config, LaunchplaneAuthzPolicy(schema_version=2))
        with (
            patch.object(
                self.store, "odoo_synchronous_lane_reservation", side_effect=AssertionError
            ),
            patch.object(
                self.store, "testing_replacement_execution_lock", side_effect=AssertionError
            ),
        ):
            for preview in (False, True):
                status, body = self.invoke(
                    self.readonly_request(preview=preview, mode="dry-run"), token="fixture-token"
                )
                self.assertEqual(status, 409, body)
                self.assertEqual(
                    body["error"]["code"], WalkthroughPrerequisite.GENERATION_MISSING.value
                )
        status, body = self.invoke(
            self.readonly_request(preview=True, mode="apply"), "preview", "fixture-token"
        )
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], WalkthroughPrerequisite.GENERATION_MISSING.value)
        self.planner.reset_mock()
        status, _ = self.invoke(
            self.readonly_request(preview=False, mode="apply"), "testing", "fixture-token"
        )
        self.assertEqual(status, 403)
        self.planner.assert_not_called()

    def test_real_dependency_refuses_terminal_and_legacy_workflow_callers(self) -> None:
        caller = workflow_identity()
        policy = LaunchplaneAuthzPolicy(
            schema_version=2,
            github_actions=(
                GitHubActionsPolicyRule(repository=caller.repository, instances=("*",)),
                GitHubActionsPolicyRule(repository=caller.repository),
            ),
        )
        for config, token in (
            (
                BearerIdentityConfig(
                    terminal_agent_token="fixture-token",
                    terminal_agent_subject="fixture-director",
                    terminal_agent_token_label="fixture",
                ),
                "fixture-token",
            ),
            (BearerIdentityConfig(), "valid-token"),
        ):
            self.use_real_identity_dependency(config, policy)
            for preview in (False, True):
                for mode in ("dry-run", "apply"):
                    with self.subTest(token=token, preview=preview, mode=mode):
                        status, body = self.invoke(
                            self.readonly_request(preview=preview, mode=mode), "fixture", token
                        )
                        self.assertEqual(status, 403, body)
            self.planner.assert_not_called()

    def test_real_scoped_operator_still_requires_its_existing_action_policy(self) -> None:
        config = BearerIdentityConfig(
            local_operator_token="fixture-token",
            local_operator_subject="scoped-operator",
            local_operator_token_label="fixture",
        )
        rule = LocalOperatorPolicyRule(
            subjects=("scoped-operator",),
            token_labels=("fixture",),
            products=("example-odoo",),
            contexts=("example",),
            instances=("testing",),
            actions=(WALKTHROUGH_ACTION,),
        )
        with scoped_agent_transport():
            for rules, expected in (((), 403), ((rule,), 409)):
                self.use_real_identity_dependency(
                    config, LaunchplaneAuthzPolicy(schema_version=2, local_operators=rules)
                )
                status, body = self.invoke(
                    self.readonly_request(preview=False, mode="apply"), "scoped", "fixture-token"
                )
                self.assertEqual(status, expected, body)
        self.account.assert_not_called()

    def test_fixed_readonly_identity_can_be_revoked_and_reopened_with_a_new_secret(self) -> None:
        request = task_request(read_only=True, task_id=canonical_json_sha256("example-odoo")[:32])
        self.plan = replace(
            self.plan, secret_name=walkthrough_secret_name(request, self.plan.binding)
        )
        self.planner.return_value = self.plan
        self.stack.enter_context(
            patch("control_plane.odoo_walkthrough.plan_walkthrough", return_value=self.plan)
        )
        provision = request.model_copy(
            update={"mode": "apply", "reviewed_plan_sha256": self.plan.digest}
        )
        status, _ = self.invoke(provision, "readonly-provision")
        self.assertEqual(status, 200)
        first_password = self.account.call_args.kwargs["payload"]["password"]
        cleanup = provision.model_copy(update={"operation": "cleanup"})
        status, response = self.invoke(cleanup, "readonly-cleanup")
        self.assertEqual(status, 200, response)
        record = self.store.find_secret_record(
            scope="context_instance",
            integration=WALKTHROUGH_SECRET_INTEGRATION,
            name=self.plan.secret_name,
            context=request.context,
            instance=request.instance,
        )
        assert record is not None
        self.assertEqual(record.status, "disabled")
        status, response = self.invoke(provision, "readonly-reopen")
        self.assertEqual(status, 200, response)
        second_password = self.account.call_args.kwargs["payload"]["password"]
        self.assertNotEqual(first_password, second_password)
        for password in (first_password, second_password):
            self.assertNotIn(password, json.dumps(response))

    def test_readonly_secret_retirement_is_limited_to_its_product_and_lane(self) -> None:
        from control_plane.secrets import write_secret_value

        request = task_request(read_only=True, task_id=canonical_json_sha256("example-odoo")[:32])
        names = [walkthrough_secret_name(request, generation) for generation in ("old", "current")]
        other = task_request(
            product="other", read_only=True, task_id=canonical_json_sha256("other")[:32]
        )
        names.append(walkthrough_secret_name(other, "old"))
        records = []
        for name in names:
            write_secret_value(
                record_store=self.store,
                scope="context_instance",
                integration=WALKTHROUGH_SECRET_INTEGRATION,
                name=name,
                plaintext_value="test-fixture-password",
                binding_key="TEST_PASSWORD",
                context_name=request.context,
                instance_name=request.instance,
                actor="fixture",
            )
            records.append(
                self.store.find_secret_record(
                    scope="context_instance",
                    integration=WALKTHROUGH_SECRET_INTEGRATION,
                    name=name,
                    context=request.context,
                    instance=request.instance,
                )
            )
        old, current, unrelated = records
        assert old is not None and current is not None and unrelated is not None
        production = write_secret_value(
            record_store=self.store,
            scope="context_instance",
            integration=WALKTHROUGH_SECRET_INTEGRATION,
            name=names[0],
            plaintext_value="isolated-production-fixture",
            binding_key="TEST_PASSWORD",
            context_name=request.context,
            instance_name="prod",
            actor="fixture",
        )
        disable_walkthrough_credentials(
            self.store, request, "fixture", keep_secret_id=current.secret_id
        )
        self.assertEqual(self.store.read_secret_record(old.secret_id).status, "disabled")
        self.assertEqual(self.store.read_secret_record(current.secret_id).status, "configured")
        self.assertEqual(self.store.read_secret_record(unrelated.secret_id).status, "configured")
        bindings = self.store.list_secret_bindings(
            integration=WALKTHROUGH_SECRET_INTEGRATION,
            context_name=request.context,
            instance_name=request.instance,
        )
        old_binding = next(binding for binding in bindings if binding.secret_id == old.secret_id)
        self.store.write_secret_binding(old_binding.model_copy(update={"status": "configured"}))
        disable_walkthrough_credentials(self.store, request, "fixture")
        self.assertEqual(self.store.read_secret_record(current.secret_id).status, "disabled")
        self.assertEqual(
            self.store.read_secret_record(production["secret_id"]).status, "configured"
        )
        reconciled = next(
            binding
            for binding in self.store.list_secret_bindings(
                integration=WALKTHROUGH_SECRET_INTEGRATION,
                context_name=request.context,
                instance_name=request.instance,
            )
            if binding.binding_id == old_binding.binding_id
        )
        self.assertEqual(reconciled.status, "disabled")

    def test_denial_happens_before_any_provider_or_secret_operation(self) -> None:
        self.allowed = False
        status, _ = self.invoke(
            task_request(mode="apply", reviewed_plan_sha256=self.plan.digest), "key"
        )
        self.assertEqual(status, 403)
        self.assertEqual(self.actions, [WALKTHROUGH_ACTION])
        self.planner.assert_not_called()
        self.account.assert_not_called()
        self.assertEqual(self.store.list_secret_records(), ())

    def test_dry_run_and_stale_plan_create_nothing(self) -> None:
        status, result = self.invoke(task_request())
        self.assertEqual((status, result["result"]["status"]), (200, "ready"))
        self.assertEqual(self.store.list_secret_records(), ())
        stale = task_request(mode="apply", reviewed_plan_sha256="d" * 64)
        self.assertEqual(self.invoke(stale, "stale")[0], 409)
        self.account.assert_not_called()

    def test_prerequisite_refusals_are_value_free_and_never_dispatch(self) -> None:
        for mode in ("dry-run", "apply"):
            for code in WalkthroughPrerequisite:
                with self.subTest(mode=mode, checkpoint=code):
                    error = WalkthroughPrerequisiteError(code)
                    error.args = ("private-password private-provider.example private-copy-id",)
                    self.planner.side_effect = error
                    status, response = self.invoke(
                        task_request(
                            mode=mode,
                            reviewed_plan_sha256=self.plan.digest if mode == "apply" else "",
                        ),
                        "refused",
                    )
                    self.assertEqual(status, 409)
                    self.assertEqual(response["detail"]["code"], code.value)
                    self.assertEqual(response["detail"]["trace_id"], "trace-fixture")
                    self.assertNotIn("private-", json.dumps(response))
        self.account.assert_not_called()
        self.browser.assert_not_called()
        self.assertEqual(self.store.list_secret_records(), ())

    def test_native_prerequisite_keeps_observation_kind_without_dispatch(self) -> None:
        from control_plane.dokploy.native_copy_stream import NativeProgramFailed
        from control_plane.copy_readback_diagnostics import ReadbackPredicate

        for kind in ("refused", "unavailable"):
            cause = NativeProgramFailed(
                "private-value", predicate=ReadbackPredicate.RUNNER_RUNNING, kind=kind
            )
            self.planner.side_effect = WalkthroughPrerequisiteError(
                WalkthroughPrerequisite.PHYSICAL_COPY, native_failure=cause
            )
            status, response = self.invoke(task_request())
            self.assertEqual(status, 409)
            self.assertEqual(response["detail"]["code"], cause.code)
            self.assertNotIn("private-value", json.dumps(response))
        self.account.assert_not_called()
        self.assertEqual(self.store.list_secret_records(), ())

    def test_unclassified_failure_retains_generic_refusal_without_private_details(self) -> None:
        self.planner.side_effect = RuntimeError("private-password private-provider.example")
        status, response = self.invoke(task_request())
        self.assertEqual(status, 409)
        self.assertNotIn(response["detail"]["code"], set(WalkthroughPrerequisite))
        self.assertNotIn("private-", json.dumps(response))
        self.account.assert_not_called()
        self.assertEqual(self.store.list_secret_records(), ())

    def test_provision_replay_browser_and_cleanup_keep_password_internal(self) -> None:
        provision = task_request(mode="apply", reviewed_plan_sha256=self.plan.digest)
        status, receipt = self.invoke(provision, "provision")
        self.assertEqual((status, receipt["result"]["status"]), (200, "pass"))
        reservation = self.store.read_idempotency_record(
            scope=walkthrough_activity_scope(provision.product),
            route_path=WALKTHROUGH_ROUTE,
            idempotency_key="provision",
        )
        assert reservation is not None
        capsule = self.store.read_provider_target_origin(reservation)
        assert capsule is not None
        self.assertEqual(
            (
                capsule.origin.product,
                capsule.origin.context,
                capsule.origin.instance,
                capsule.origin.target_id,
            ),
            (
                provision.product,
                provision.context,
                "testing",
                self.plan.connection.evidence.target_id,
            ),
        )
        password = self.account.call_args.kwargs["payload"]["password"]
        self.assertTrue(password)
        self.assertNotIn(password, json.dumps(receipt))
        record = self.store.list_secret_records()[0]
        version = self.store.read_secret_version(record.current_version_id)
        self.assertNotIn(password, version.ciphertext)
        self.assertEqual(self.invoke(provision, "provision")[1], receipt)
        self.assertEqual(self.account.call_count, 1)
        run = task_request(operation="run", mode="apply", reviewed_plan_sha256=self.plan.digest)
        status, signed_in = self.invoke(run, "browser")
        self.assertTrue(signed_in["result"]["signed_in"])
        self.assertEqual(self.browser.call_args.kwargs["password"], password)
        self.assertNotIn(password, json.dumps(signed_in))
        cleanup = task_request(
            operation="cleanup", mode="apply", reviewed_plan_sha256=self.plan.digest
        )
        self.assertEqual(self.invoke(cleanup, "cleanup")[1]["result"]["status"], "pass")
        self.assertEqual(self.store.read_secret_record(record.secret_id).status, "disabled")
        self.assertTrue(all(b.status == "disabled" for b in self.store.list_secret_bindings()))

    def test_browser_exception_is_value_free_and_never_replays_transactions(self) -> None:
        provision = task_request(mode="apply", reviewed_plan_sha256=self.plan.digest)
        self.invoke(provision, "provision")
        password = self.account.call_args.kwargs["payload"]["password"]
        self.browser.side_effect = RuntimeError("cookie=session-secret; password=" + password)
        run = task_request(operation="run", mode="apply", reviewed_plan_sha256=self.plan.digest)
        status, result = self.invoke(run, "failed-browser")
        self.assertEqual(status, 409)
        self.assertNotIn(password, json.dumps(result))
        self.assertNotIn("session-secret", json.dumps(result))
        self.planner.side_effect = ValueError("expired or held or changed runtime")
        status, recovered = self.invoke(run, "failed-browser")
        self.assertEqual((status, recovered["result"]["status"]), (200, "unknown"))
        self.assertEqual(self.browser.call_count, 1)

    def test_unobserved_dispatch_keeps_the_fence_and_never_retries_account_writes(self) -> None:
        self.account.side_effect = RuntimeError("provider-private-password")
        provision = task_request(mode="apply", reviewed_plan_sha256=self.plan.digest)
        self.assertEqual(self.invoke(provision, "unknown")[0], 409)
        self.finished.return_value = False
        self.planner.side_effect = ValueError("lane changed")
        status, response = self.invoke(provision, "unknown")
        self.assertEqual(status, 409)
        self.assertNotIn("provider-private-password", json.dumps(response))
        self.assertEqual(self.account.call_count, 1)
        original = self.store.read_idempotency_record(
            scope=walkthrough_activity_scope(task_request().product),
            route_path=WALKTHROUGH_ROUTE,
            idempotency_key="unknown",
        )
        assert original is not None

    def test_pre_dispatch_plan_failure_releases_its_reservation(self) -> None:
        with patch(
            "control_plane.odoo_walkthrough.plan_walkthrough", side_effect=ValueError("changed")
        ):
            status, _ = self.invoke(
                task_request(mode="apply", reviewed_plan_sha256=self.plan.digest), "not-dispatched"
            )
        self.assertEqual(status, 409)
        self.account.assert_not_called()
        self.assertIsNone(
            self.store.read_idempotency_record(
                scope=walkthrough_activity_scope(task_request().product),
                route_path=WALKTHROUGH_ROUTE,
                idempotency_key="not-dispatched",
            )
        )

    def test_live_original_lease_cannot_be_settled_or_inspected_as_an_ended_dispatch(self) -> None:
        from control_plane.odoo_walkthrough import WalkthroughAdapter

        provision = task_request(mode="apply", reviewed_plan_sha256=self.plan.digest)
        identity = LocalOperatorIdentity(subject="test-agent", token_label="test-token")
        actor = walkthrough_actor(identity)
        adapter = WalkthroughAdapter(
            store=self.store,
            root=self.root,
            request=provision,
            actor=actor,
            plan=self.plan,
            trace="live",
        )
        acquired = self.store.reserve_mutation(
            scope=walkthrough_activity_scope(task_request().product),
            route_path=WALKTHROUGH_ROUTE,
            idempotency_key="live",
            request_fingerprint=walkthrough_fingerprint(actor, provision),
            lease_owner="other-live-worker",
            reconciliation_key=self.plan.digest,
            provider_target_key=adapter.target_key(),
            provider_target_origin=adapter.provider_target_origin(),
        )
        self.planner.side_effect = ValueError("current lane is held")
        status, response = self.invoke(provision, "live")
        self.assertEqual(status, 409)
        self.assertEqual(response["detail"]["code"], WALKTHROUGH_RECONCILIATION_REQUIRED)
        self.finished.assert_not_called()
        self.account.assert_not_called()

        assert acquired.record is not None
        reservation = acquired.record
        custody = self.store.read_provider_target_origin(reservation)
        reserve = self.store.reserve_mutation

        def reserve_after_clean_release(**kwargs: Any) -> Any:
            self.assertEqual(
                self.store.release_reserved_mutation(reservation=reservation).status, "released"
            )
            return reserve(**kwargs)

        with patch.object(self.store, "reserve_mutation", side_effect=reserve_after_clean_release):
            status, response = self.invoke(provision, "live")
        self.assertEqual(status, 409)
        self.assertEqual(response["detail"]["code"], WALKTHROUGH_RECONCILIATION_REQUIRED)
        self.assertEqual(self.store.read_provider_target_origin(reservation), custody)
        self.assertIsNone(
            self.store.read_idempotency_record(
                scope=reservation.scope,
                route_path=reservation.route_path,
                idempotency_key=reservation.idempotency_key,
            )
        )
        self.finished.assert_not_called()
        self.account.assert_not_called()

    def test_screenshot_bytes_are_transient_and_replay_keeps_only_their_digest(self) -> None:
        self.invoke(task_request(mode="apply", reviewed_plan_sha256=self.plan.digest), "provision")
        png = base64.b64encode(b"private-png-fixture").decode()
        self.browser.return_value = (1, (png,))
        run = task_request(operation="run", mode="apply", reviewed_plan_sha256=self.plan.digest)
        status, first = self.invoke(run, "screenshot")
        self.assertEqual(status, 200)
        self.assertEqual(first["result"]["screenshots"], [png])
        replay = self.invoke(run, "screenshot")[1]
        self.assertEqual(replay["result"]["screenshots"], [])
        self.assertEqual(
            first["result"]["screenshot_sha256"], replay["result"]["screenshot_sha256"]
        )
        stored = self.store.read_idempotency_record(
            scope=walkthrough_activity_scope(task_request().product),
            route_path=WALKTHROUGH_ROUTE,
            idempotency_key="screenshot",
        )
        assert stored is not None
        self.assertNotIn(png, json.dumps(stored.response_payload))

    def test_uploaded_csv_reaches_the_browser_but_no_receipt_or_stored_record(self) -> None:
        self.invoke(task_request(mode="apply", reviewed_plan_sha256=self.plan.digest), "provision")
        marker = "Fictional CSV marker"
        run = task_request(
            operation="run",
            mode="apply",
            reviewed_plan_sha256=self.plan.digest,
            steps=(
                {
                    "action": "upload",
                    "selector": "input[name=ufile]",
                    "value": f"id,name\n__import__.fixture,{marker}\n",
                },
            ),
        )
        status, receipt = self.invoke(run, "upload")
        self.assertEqual((status, receipt["result"]["status"]), (200, "pass"))
        self.assertEqual(self.browser.call_args.kwargs["steps"], run.steps)
        stored = self.store.read_idempotency_record(
            scope=walkthrough_activity_scope(run.product),
            route_path=WALKTHROUGH_ROUTE,
            idempotency_key="upload",
        )
        assert stored is not None
        for retained in (
            json.dumps(receipt),
            stored.model_dump_json(),
            json.dumps(self.store.read_original_mutation_intent(stored)),
        ):
            self.assertNotIn(marker, retained)

    def test_changed_task_cannot_reuse_a_key(self) -> None:
        first = task_request(mode="apply", reviewed_plan_sha256=self.plan.digest)
        self.invoke(first, "same-key")
        second = first.model_copy(update={"task_id": "2" * 32})
        self.assertEqual(self.invoke(second, "same-key")[0], 409)
        self.assertEqual(self.account.call_count, 1)

    def test_definite_consumer_refusal_is_terminal_and_does_not_block_cleanup(self) -> None:
        self.account.return_value = {"account_id": 0, "status": "fail"}
        status, receipt = self.invoke(
            task_request(mode="apply", reviewed_plan_sha256=self.plan.digest), "refused"
        )
        self.assertEqual((status, receipt["result"]["status"]), (200, "fail"))
        self.browser.assert_not_called()
        self.account.return_value = {"account_id": 0, "status": "pass"}
        cleanup = task_request(
            operation="cleanup", mode="apply", reviewed_plan_sha256=self.plan.digest
        )
        self.assertEqual(self.invoke(cleanup, "after-refusal")[1]["result"]["status"], "pass")
        self.assertTrue(
            all(record.status == "disabled" for record in self.store.list_secret_records())
        )

    def test_cleanup_needs_no_password_or_secret_record(self) -> None:
        self.account.return_value = {"account_id": 0, "status": "pass"}
        with patch(
            "control_plane.odoo_walkthrough._decrypt_secret_value",
            side_effect=AssertionError("cleanup must not decrypt"),
        ):
            status, receipt = self.invoke(
                task_request(
                    operation="cleanup", mode="apply", reviewed_plan_sha256=self.plan.digest
                ),
                "empty-cleanup",
            )
        self.assertEqual((status, receipt["result"]["status"]), (200, "pass"))
        self.assertEqual(self.store.list_secret_records(), ())
        self.assertNotIn("password", self.account.call_args.kwargs["payload"])

    def test_new_staff_activity_stops_browser_before_another_step(self) -> None:
        self.invoke(task_request(mode="apply", reviewed_plan_sha256=self.plan.digest), "provision")
        self.unused.return_value = False

        def browser(**kwargs: Any) -> tuple[int, tuple[str, ...]]:
            kwargs["checkpoint"]()
            raise AssertionError("Browser must stop at the usage checkpoint")

        self.browser.side_effect = browser
        with patch("control_plane.odoo_walkthrough.require_drill_use_unprotected"):
            status, _ = self.invoke(
                task_request(operation="run", mode="apply", reviewed_plan_sha256=self.plan.digest),
                "staff-arrived",
            )
        self.assertEqual(status, 409)
        self.unused.assert_called_once()
        self.assertNotIn("password", self.unused.call_args.kwargs["intent"])


class AccountProgramTests(unittest.TestCase):
    """Execute the shipped consumer against a tiny ORM, including staff negatives."""

    parameter_api = ("get_param", "set_param")

    def test_empty_publication_account_requires_absent_restore_witness_and_keeps_task_custody(
        self,
    ) -> None:
        self.request.update(copy_binding="empty:" + "a" * 64, copy_witness="")
        with self.assertRaises(RuntimeError):
            self.execute()
        self.users.create.assert_not_called()
        self.parameters.pop(TESTING_COPY_COMPLETION_PARAMETER)
        self.request.pop("copy_witness")
        with self.assertRaises(RuntimeError):
            self.execute()
        self.users.create.assert_not_called()
        self.request["copy_witness"] = ""
        self.assertEqual(self.execute()["status"], "pass")
        self.user.login = WALKTHROUGH_LOGIN_PREFIX + self.request["task_id"]
        self.request["operation"] = "cleanup"
        self.user.write.side_effect = lambda updates: setattr(
            self.user, "active", updates["active"]
        )
        self.assertEqual(self.execute()["status"], "pass")
        self.request["copy_binding"] = "another-empty-publication"
        self.request["binding"] = "another-task-copy-binding"
        with self.assertRaises(RuntimeError):
            self.execute()

    def setUp(self) -> None:
        self.addCleanup(logging.disable, logging.root.manager.disable)
        self.enterContext(patch.dict(sys.modules, {"odoo_website_settings": None}))
        self.readonly_policy = SimpleNamespace()
        self.enterContext(
            patch.dict(
                sys.modules,
                {"odoo.addons.launchplane_readonly": SimpleNamespace(policy=self.readonly_policy)},
            )
        )
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.parameters: dict[str, str] = {TESTING_COPY_COMPLETION_PARAMETER: "testing-copy"}
        self.user = MagicMock()
        self.user.id, self.user.login, self.user.active = 17, "", True
        self.user.__len__.return_value = 1
        self.user.has_group.return_value = False
        self.users = MagicMock()
        self.users.with_context.return_value = self.users
        self.users.search_count.return_value = 0

        def create_user(values: dict[str, Any]) -> MagicMock:
            self.user.login = values["login"]
            return self.user

        self.users.create.side_effect = create_user
        self.users.browse.return_value.exists.return_value = self.user
        read, write = self.parameter_api
        parameters = MagicMock(spec=["sudo", read, write])
        getattr(parameters, read).side_effect = lambda key, default="": self.parameters.get(
            key, default
        )
        getattr(parameters, write).side_effect = self.parameters.__setitem__
        self.env = MagicMock()
        models = {"res.users": self.users, "ir.config_parameter": parameters}
        self.env.__getitem__.side_effect = lambda name: models[name]
        for model in models.values():
            model.sudo.return_value = model
        self.env.cr.fetchone.return_value = (False,)
        self.isolation_database = sqlite3.connect(":memory:")
        self.addCleanup(self.isolation_database.close)
        seed(self.isolation_database)
        isolation_cursor = SqliteCursor(self.isolation_database)
        namespace: dict[str, Any] = {}
        exec(connection_isolation_library(), namespace)
        namespace["connection_isolation"](isolation_cursor, apply=True)
        sql_result = False

        def execute(query: str, bindings: tuple[object, ...] = ()) -> None:
            nonlocal sql_result
            sql_result = "pg_advisory_xact_lock" not in query and "res_users_log" not in query
            if sql_result:
                isolation_cursor.execute(query, bindings)

        self.env.cr.execute.side_effect = execute
        self.env.cr.fetchone.side_effect = lambda: (
            isolation_cursor.fetchone() if sql_result else self.env.cr.fetchone.return_value
        )
        self.env.cr.fetchall.side_effect = isolation_cursor.fetchall
        group = MagicMock()
        group._name, group.id = "res.groups", 8
        self.env.ref.return_value = group
        self.request: dict[str, Any] = {
            "instance": "testing",
            "copy_binding": "testing-copy",
            "task_id": "1" * 32,
            "binding": "task-binding",
            "usage_since": "2026-10-15T00:00:00Z",
            "operation": "provision",
            "groups": ["base.group_user"],
            "password": "test-only-secret",
            "dispatch_deadline": int(time.time()) + WALKTHROUGH_DISPATCH_SECONDS,
        }

    def execute(self) -> dict[str, Any]:
        output = Path(self.directory.name) / (
            str(len(list(Path(self.directory.name).iterdir()))) + ".json"
        )
        exec(
            compile(ACCOUNT_ODOO_PROGRAM, "testing-account-consumer", "exec"),
            {
                "env": self.env,
                "request": {**self.request, "result_file": str(output)},
            },
        )
        return json.loads(output.read_text())  # type: ignore[no-any-return]

    def test_readonly_preview_uses_qualified_fixture_account_without_business_groups(self) -> None:
        self.request.update(
            {
                "read_only": True,
                "instance": "example-pr-12",
                "groups": [WALKTHROUGH_READONLY_GROUP],
                "identity": {
                    "environment_kind": "preview",
                    "preview_id": "preview-fixture",
                    "preview_generation_id": "generation-fixture",
                },
            }
        )
        self.parameters.pop(TESTING_COPY_COMPLETION_PARAMETER)
        self.user.login = WALKTHROUGH_LOGIN_PREFIX + self.request["task_id"]
        self.user.has_group.side_effect = lambda group: group == WALKTHROUGH_READONLY_GROUP
        self.users._launchplane_readonly_test_identity.return_value = self.user
        self.assertEqual(self.execute()["account_id"], self.user.id)
        self.users.create.assert_not_called()
        self.assertEqual(self.user.write.call_args.args[0]["password"], self.request["password"])
        self.assertTrue(self.user.write.call_args.args[0]["active"])
        self.users._launchplane_readonly_test_identity.assert_called_once_with(
            self.request["identity"],
            self.user.login,
            create=False,
        )
        self.execute()
        self.assertEqual(self.user.write.call_args.args[0]["password"], self.request["password"])
        self.request.update({"binding": "new-generation-binding", "operation": "cleanup"})
        self.user.write.side_effect = lambda updates: setattr(
            self.user, "active", updates["active"]
        )
        self.execute()
        self.assertFalse(self.user.active)
        self.request.update({"operation": "provision", "password": "reopened-private-password"})
        self.execute()
        self.assertTrue(self.user.active)
        self.assertEqual(self.user.write.call_args.args[0]["password"], self.request["password"])

    def configure_readonly_identity(self) -> None:
        self.request.update(
            {
                "read_only": True,
                "groups": [WALKTHROUGH_READONLY_GROUP],
                "identity": {"environment_kind": "stable"},
            }
        )
        self.user.login = WALKTHROUGH_LOGIN_PREFIX + self.request["task_id"]
        self.user.has_group.side_effect = lambda name: name == WALKTHROUGH_READONLY_GROUP
        self.users._launchplane_readonly_test_identity.return_value = self.user

    def test_readonly_marker_uses_image_policy_for_provision_and_run(self) -> None:
        self.configure_readonly_identity()
        typed = task_request(read_only=True, task_id=canonical_json_sha256("example-odoo")[:32])
        self.request.update(
            task_id=typed.task_id,
            groups=typed.groups,
            identity={"environment_kind": "stable", "product": typed.product},
        )
        self.user.login = WALKTHROUGH_LOGIN_PREFIX + typed.task_id
        marker_key = "image-owned-operative-marker"
        derive_key = MagicMock(return_value=marker_key)
        self.readonly_policy.operative_marker_key = derive_key
        for operation in ("provision", "run"):
            with self.subTest(operation=operation):
                self.request["operation"] = operation
                self.assertEqual(self.execute()["account_id"], self.user.id)
                derive_key.assert_called_with(typed.product)
        self.assertEqual(derive_key.call_count, 2)
        self.assertEqual(json.loads(self.parameters[marker_key])["account_id"], self.user.id)
        self.assertNotIn(WALKTHROUGH_MARKER_PREFIX + typed.task_id, self.parameters)
        self.users.create.assert_not_called()

    def test_readonly_account_refuses_missing_product_guard_and_role_escalation(self) -> None:
        self.configure_readonly_identity()
        self.users._launchplane_readonly_test_identity.side_effect = RuntimeError(
            "No product guard"
        )
        with self.assertRaises(RuntimeError):
            self.execute()
        self.user.write.assert_not_called()
        self.users.create.assert_not_called()
        self.users._launchplane_readonly_test_identity.reset_mock()
        self.request["groups"] = ["stock.group_stock_user"]
        with self.assertRaises(RuntimeError):
            self.execute()
        self.users._launchplane_readonly_test_identity.assert_not_called()

    def test_readonly_cleanup_revokes_its_marker_account_when_the_guard_is_unavailable(
        self,
    ) -> None:
        self.configure_readonly_identity()
        self.execute()
        self.users._launchplane_readonly_test_identity.side_effect = RuntimeError("Guard removed")
        self.user.has_group.side_effect = AssertionError("Cleanup cannot require a role")
        self.user.write.side_effect = lambda updates: setattr(
            self.user, "active", updates["active"]
        )
        self.request.update({"operation": "cleanup", "binding": "current-generation"})
        with patch.dict(sys.modules, {"odoo.addons.launchplane_readonly": None}):
            result = self.execute()
        self.assertEqual(result["status"], "pass")
        self.assertFalse(self.user.active)
        self.assertNotEqual(self.user.write.call_args.args[0]["password"], self.request["password"])

    def test_readonly_hook_cannot_replace_an_existing_marker_account(self) -> None:
        self.configure_readonly_identity()
        self.execute()
        replacement = MagicMock(id=self.user.id + 1, login=self.user.login, active=True)
        replacement.__len__.return_value = 1
        replacement.has_group.side_effect = lambda name: name == WALKTHROUGH_READONLY_GROUP
        self.users._launchplane_readonly_test_identity.return_value = replacement
        with self.assertRaises(RuntimeError):
            self.execute()
        replacement.write.assert_not_called()

    def test_readonly_reprovision_replaces_the_password_on_an_active_marker(self) -> None:
        self.configure_readonly_identity()
        self.execute()
        self.request["password"] = "current-service-secret"
        self.execute()
        self.assertEqual(self.user.write.call_args.args[0]["password"], self.request["password"])

    def test_readonly_reprovision_never_commits_forbidden_privileges(self) -> None:
        self.configure_readonly_identity()
        self.execute()
        self.env.cr.commit.reset_mock()
        self.user.has_group.return_value = True
        self.user.has_group.side_effect = None
        with self.assertRaises(RuntimeError):
            self.execute()
        self.env.cr.commit.assert_not_called()

    def test_readonly_cleanup_revokes_a_reactivated_closed_marker(self) -> None:
        self.configure_readonly_identity()
        self.execute()
        self.user.write.side_effect = lambda updates: setattr(
            self.user, "active", updates["active"]
        )
        self.request["operation"] = "cleanup"
        self.execute()
        self.user.active = True
        self.execute()
        self.assertFalse(self.user.active)

    def test_provision_preserves_staff_and_does_not_reset_existing_task(self) -> None:
        self.readonly_policy.operative_marker_key = MagicMock(
            side_effect=AssertionError("Generic tasks cannot use the read-only policy")
        )
        self.assertEqual(self.execute()["account_id"], self.user.id)
        self.users.create.assert_called_once()
        self.user.write.assert_not_called()
        self.execute()
        self.users.create.assert_called_once()
        self.user.write.assert_not_called()

    def test_connection_isolation_must_still_pass_before_each_account_operation(self) -> None:
        self.execute()
        self.users.create.reset_mock()
        self.env.cr.commit.reset_mock()
        self.isolation_database.execute("UPDATE res_company SET stock_move_sms_validation = true")
        for operation in ("provision", "run", "cleanup"):
            with self.subTest(operation=operation):
                self.request["operation"] = operation
                with self.assertRaises(RuntimeError):
                    self.execute()
        self.users.create.assert_not_called()
        self.user.write.assert_not_called()
        self.env.cr.commit.assert_not_called()

    def test_existing_login_or_wrong_copy_refuses_without_writing(self) -> None:
        self.users.search_count.return_value = 1
        with self.assertRaises(RuntimeError):
            self.execute()
        self.users.create.assert_not_called()
        self.user.write.assert_not_called()
        self.parameters[TESTING_COPY_COMPLETION_PARAMETER] = "another-copy"
        with self.assertRaises(RuntimeError):
            self.execute()
        self.env.cr.commit.assert_not_called()

    def test_production_and_recent_staff_signin_refuse_without_account_change(self) -> None:
        self.request["instance"] = "prod"
        with self.assertRaises(RuntimeError):
            self.execute()
        self.request["instance"] = "testing"
        self.env.cr.fetchone.return_value = (True,)
        with self.assertRaises(RuntimeError):
            self.execute()
        self.users.create.assert_not_called()
        self.user.write.assert_not_called()

    def test_cleanup_archives_only_the_witnessed_task_and_changes_its_password(self) -> None:
        self.execute()
        original_execute = self.env.cr.execute.side_effect

        def execute(query: str, *args: Any) -> None:
            if "res_users_log" in query:
                raise RuntimeError("login history unavailable")
            original_execute(query, *args)

        self.env.cr.execute.side_effect = execute
        self.request["operation"] = "cleanup"
        self.user.write.side_effect = lambda updates: setattr(
            self.user, "active", updates["active"]
        )
        self.execute()
        values = self.user.write.call_args.args[0]
        self.assertFalse(values["active"])
        self.assertNotEqual(values["password"], self.request["password"])
        self.request["operation"] = "provision"
        with self.assertRaises(RuntimeError):
            self.execute()
        self.request["operation"] = "cleanup"
        self.user.write.reset_mock()
        self.execute()
        self.user.write.assert_not_called()

    def test_foreign_task_is_never_adopted(self) -> None:
        self.execute()
        self.user.login = "staff"
        with self.assertRaises(RuntimeError):
            self.execute()
        self.user.write.assert_not_called()

    def test_cleanup_of_interrupted_provision_can_prove_no_account_exists(self) -> None:
        self.request["operation"] = "cleanup"
        self.assertEqual(self.execute()["account_id"], 0)
        self.users.create.assert_not_called()
        self.user.write.assert_not_called()

    def test_existing_task_groups_cannot_be_changed_by_another_provision_request(self) -> None:
        self.execute()
        self.request["groups"] = ["stock.group_stock_manager"]
        with self.assertRaises(RuntimeError):
            self.execute()
        self.user.write.assert_not_called()

    def test_run_and_cleanup_use_stored_groups_without_repeating_provision_input(self) -> None:
        self.request["groups"] = ["stock.group_stock_user"]
        self.execute()
        self.request.update(operation="run", groups=["base.group_user"])
        self.execute()
        self.user.write.assert_not_called()
        self.request["operation"] = "cleanup"
        self.user.write.side_effect = lambda updates: setattr(
            self.user, "active", updates["active"]
        )
        self.execute()
        self.assertFalse(self.user.active)

    def test_late_consumer_refuses_before_account_or_parameter_writes(self) -> None:
        self.request["dispatch_deadline"] = int(time.time()) - 1
        before = self.parameters.copy()
        with self.assertRaises(RuntimeError):
            self.execute()
        self.assertEqual(self.parameters, before)
        self.users.create.assert_not_called()
        self.user.write.assert_not_called()

    def test_groups_implying_administration_refuse_before_commit(self) -> None:
        self.user.has_group.return_value = True
        with self.assertRaises(RuntimeError):
            self.execute()
        self.env.cr.commit.assert_not_called()

    def test_application_groups_cannot_imply_export_or_unsanitized_html(self) -> None:
        self.request["groups"] = ["example.group_business"]
        for forbidden in ("base.group_allow_export", "base.group_sanitize_override"):
            self.user.has_group.side_effect = lambda name: name == forbidden
            with self.assertRaises(RuntimeError):
                self.execute()
        self.env.cr.commit.assert_not_called()

    def test_commit_failure_has_no_passing_consumer_receipt(self) -> None:
        self.env.cr.commit.side_effect = RuntimeError("commit failed")
        with self.assertRaises(RuntimeError):
            self.execute()
        self.assertEqual(list(Path(self.directory.name).iterdir()), [])

    def test_fixed_host_wrapper_executes_stdin_consumer_and_writes_only_terminal_journal(
        self,
    ) -> None:
        self._exercise_fixed_host_wrapper()

    def test_fixed_host_wrapper_rolls_back_clean_refusal_and_finishes_its_journal(self) -> None:
        self.env.ref.side_effect = ValueError("private consumer refusal")
        self._exercise_fixed_host_wrapper(consumer_refuses=True)
        self.env.cr.rollback.assert_called_once()
        self.env.cr.commit.assert_not_called()

    def test_fixed_host_wrapper_preserves_unknown_when_commit_result_is_ambiguous(self) -> None:
        self.env.cr.commit.side_effect = RuntimeError("private ambiguous commit")
        self._exercise_fixed_host_wrapper(commit_unknown=True)

    def _exercise_fixed_host_wrapper(
        self, *, consumer_refuses: bool = False, commit_unknown: bool = False
    ) -> None:
        identity = RuntimeIdentity(
            product="example-odoo",
            context="example",
            instance="testing",
            deployment_record_id="deployment",
            artifact_id="artifact",
            source_git_ref="a" * 40,
            image_reference="example@sha256:" + "b" * 64,
        )
        payload = {
            **self.request,
            "database": "testing",
            "project": "fixture",
            "dispatch_id": "d" * 64,
            "identity": identity.model_dump(mode="json"),
            "identity_key": next(iter(runtime_identity_env(identity))),
            "image": identity.image_reference,
            "account_program": ACCOUNT_ODOO_PROGRAM,
        }
        environment = {
            **runtime_identity_env(identity),
            "PLATFORM_INSTANCE": "testing",
            "ODOO_DB_HOST": "database",
            "ODOO_DB_NAME": "testing",
        }
        startup = SimpleNamespace(
            _load_settings=lambda args: args,
            _write_runtime_config=lambda settings: print("private startup noise"),
            _build_odoo_shell_command=lambda settings: ["odoo", "shell"],
            _odoo_environment=lambda settings: {},
        )
        original_path = Path
        output = io.StringIO()
        invocations: list[list[str]] = []

        def run(arguments: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            invocations.append(arguments)
            if arguments[:2] == ["docker", "ps"]:
                raw = b"fixture-runner\n"
            elif arguments[:2] == ["docker", "inspect"]:
                raw = json.dumps(
                    [
                        {
                            "Config": {
                                "Env": [key + "=" + value for key, value in environment.items()],
                                "Image": identity.image_reference,
                            }
                        }
                    ]
                ).encode()
            elif arguments[:2] == ["docker", "exec"]:
                private = io.StringIO()
                with (
                    patch.object(sys, "stdin", io.StringIO(kwargs["input"].decode())),
                    patch.object(sys, "stdout", private),
                ):
                    exec(compile(arguments[-1], "container-wrapper", "exec"), {})
                raw = private.getvalue().encode()
            else:
                exec(compile(kwargs["input"].decode(), "odoo-consumer", "exec"), {"env": self.env})
                raw = b"discarded private output"
            return subprocess.CompletedProcess(arguments, 0, stdout=raw, stderr=b"")

        with (
            patch("subprocess.run", side_effect=run),
            patch.dict(sys.modules, {"run_odoo_startup": startup}),
            patch.object(sys, "path", sys.path.copy()),
            patch.object(sys, "stdout", output),
            patch.object(
                sys,
                "argv",
                ["host", base64.b64encode(json.dumps(payload).encode()).decode(), "FRAME:"],
            ),
            patch(
                "pathlib.Path",
                side_effect=lambda path: (
                    original_path(self.directory.name) / "journal"
                    if path == WALKTHROUGH_JOURNAL_DIRECTORY
                    else original_path(path)
                ),
            ),
        ):
            exec(compile(ACCOUNT_HOST_PROGRAM, "account-host", "exec"), {})
        self.assertNotIn(self.request["password"], output.getvalue())
        self.assertNotIn("private startup noise", output.getvalue())
        self.assertNotIn("private consumer refusal", output.getvalue())
        self.assertNotIn("private ambiguous commit", output.getvalue())
        self.assertEqual(
            json.loads(output.getvalue().removeprefix("FRAME:"))["status"],
            "unknown" if commit_unknown else "fail" if consumer_refuses else "pass",
        )
        self.assertTrue(
            json.loads(
                (original_path(self.directory.name) / "journal" / ("d" * 64 + ".json")).read_text()
            )["finished"]
        )
        self.assertTrue(any(arguments[:2] == ["docker", "exec"] for arguments in invocations))
        self.assertTrue(
            all(
                self.request["password"] not in argument
                for arguments in invocations
                for argument in arguments
            )
        )
        from control_plane.dokploy.odoo_walkthrough import ACCOUNT_JOURNAL_READ_PROGRAM

        def read_journal() -> bool:
            receipt = io.StringIO()
            with (
                patch.object(sys, "stdout", receipt),
                patch.object(
                    sys,
                    "argv",
                    [
                        "host",
                        base64.b64encode(
                            json.dumps(
                                {"dispatch_id": payload["dispatch_id"], "mode": "quiescence"}
                            ).encode()
                        ).decode(),
                        "FRAME:",
                    ],
                ),
                patch(
                    "pathlib.Path",
                    side_effect=lambda path: (
                        original_path(self.directory.name) / "journal"
                        if path == WALKTHROUGH_JOURNAL_DIRECTORY
                        else original_path(path)
                    ),
                ),
            ):
                exec(compile(ACCOUNT_JOURNAL_READ_PROGRAM, "journal-reader", "exec"), {})
            return json.loads(receipt.getvalue().removeprefix("FRAME:"))["clear"] is True

        self.assertEqual(read_journal(), not commit_unknown)
        journal = (
            original_path(self.directory.name) / "journal" / (str(payload["dispatch_id"]) + ".json")
        )
        journal.write_text(json.dumps({"finished": False}))
        self.assertFalse(read_journal())
        journal.unlink()
        self.assertFalse(read_journal())


class TypedAccountProgramTests(AccountProgramTests):
    parameter_api = ("get_str", "set_str")
