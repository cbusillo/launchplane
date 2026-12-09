from contextlib import ExitStack
from functools import partial
from typing import Any, Literal, cast
from datetime import UTC, datetime
from collections.abc import Callable
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from httpx2 import Response
from control_plane.storage.postgres import PostgresRecordStore
from control_plane.contracts.odoo_prod_promotion_operation import OdooProdPromotionCheckpoint
from control_plane.contracts.promotion_record import (
    ArtifactIdentityReference,
    BackupGateEvidence,
    HealthcheckEvidence,
    PromotionRecord,
)
from control_plane.workflows.odoo_stable_target_replacement import (
    TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE,
)
from control_plane.contracts.odoo_stable_target_replacement import (
    OdooStableTargetReplacementApplyResult,
)
from control_plane.service_deploy_drain import prepare as prepare_drain
from tests.test_client_release import _deployment
from tests.test_release_review import decision
import asyncio
import os
import threading
import unittest

import click
from unittest.mock import patch

from control_plane.client_release import read_client_release_run
from control_plane import client_release_odoo_continuation
from control_plane.contracts.deployment_record import ResolvedTargetEvidence
from control_plane.http_app import create_launchplane_fastapi_app
from control_plane.service_auth import BearerIdentityConfig, LaunchplaneAuthzPolicy
from tests.http_app_test_support import _RejectingVerifier
from tests.support.http import request
from control_plane.workflows.odoo_stable_target_replacement import OdooStableTargetRuntimeSnapshot
from control_plane.contracts.backup_gate_record import BackupGateRecord
from control_plane.workflows.odoo_prod_backup_gate import (
    BACKUP_GATE_SOURCE,
    OdooProdBackupGateResult,
)
from control_plane.workflows.odoo_stable_operation_worker import (
    run_odoo_stable_operation_worker_once,
)
from control_plane.workflows.odoo_stable_target_replacement import (
    OdooStableTargetReplacementPlan,
    execute_odoo_stable_target_replacement_apply,
)
from control_plane.workflows.production_backup_gate_operation_worker import (
    run_production_backup_gate_operation_worker_once,
)
from tests.test_client_release import ClientReleaseFixture, PRODUCT, CONTEXT, _backup_binding
from tests.test_production_backup_provider import BackupHost, setup_memory_files
from tests.test_release_review import BASE, HEAD
from control_plane.contracts.odoo_prod_promotion_operation import (
    DEFAULT_ODOO_STABLE_WORKER_MAX_ATTEMPTS,
    OdooProdPromotionOperationRecord,
    OdooProdPromotionRunResult,
)
from control_plane.odoo_release_recovery import odoo_release_wrote_production
from control_plane.release_review import build_release_review


class OdooAcceptedContinuationTests(ClientReleaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self, *, queue_promotion: bool = True) -> None:
        super().setUp()
        setup_memory_files(self)
        self.logical_ids: list[str] = []
        baseline = self.store.read_deployment_record("deployment-prod-1")
        baseline.resolved_target = ResolvedTargetEvidence(
            target_id="fixture-target", target_type="compose", target_name="example-prod"
        )
        self.store.write_deployment_record(
            baseline.model_validate(baseline.model_dump(mode="json"))
        )
        self.switch("promote")
        self.accepted = self.accept()
        (self.backup_id,) = self.advance()
        self.capture_backup()
        if queue_promotion:
            (self.operation_id,) = self.advance()
            self.original = self.store.read_odoo_prod_promotion_operation_record(self.operation_id)
        self.plan = OdooStableTargetReplacementPlan(
            plan_status="blocked",
            product=PRODUCT,
            context=CONTEXT,
            instance="prod",
            strategy="recreate-in-place",
            target_record_found=True,
            target_id_record_found=True,
            inventory_found=True,
            expected_next_target_name="example-prod",
            expected_artifact_id="artifact-testing",
            blockers=("Provider-only fixture setting is not recorded.",),
            blocker_codes=("provider_keys_unrecorded",),
            blocker_keys={"provider_keys_unrecorded": ("EXAMPLE_SETTING",)},
        )

    def capture_backup(self) -> None:
        with (
            patch(
                "control_plane.workflows.production_backup_gate.resolve_guest_capture_values",
                return_value={
                    "PRODUCTION_BACKUP_SSH_PRIVATE_KEY": "synthetic",
                    "PRODUCTION_BACKUP_SSH_KNOWN_HOSTS": "synthetic",
                },
            ),
            patch(
                "control_plane.workflows.production_backup_provider.subprocess.run",
                side_effect=BackupHost().run,
            ),
        ):
            capture = run_production_backup_gate_operation_worker_once(
                record_store=self.store,
                control_plane_root_path=self.root,
                lease_owner="fixture-backup",
            )
        self.assertTrue(capture.terminal_write_committed)

    def providers(self, *, decision_inputs: bool = False) -> ExitStack:
        stack = ExitStack()
        for module in (
            "workflows.production_promotion_backup",
            "client_release_backup_continuation",
        ):
            stack.enter_context(
                patch(
                    f"control_plane.{module}.resolve_production_backup_binding",
                    side_effect=_backup_binding,
                )
            )
        self.addCleanup(stack.close)
        if decision_inputs:
            stack.enter_context(
                patch(
                    "control_plane.release_review.launchplane_github_token",
                    side_effect=AssertionError("An accepted release reads no GitHub"),
                )
            )
        else:
            stack.enter_context(
                patch(
                    "control_plane.release_review.current_release_review",
                    side_effect=lambda **kwargs: build_release_review(
                        store=cast(Any, self.store),
                        profile=kwargs["profile"],
                        read=self.review_read,
                    ),
                )
            )
            stack.enter_context(
                patch(
                    "control_plane.workflows.odoo_prod_promotion_run.resolve_odoo_prod_promotion_inputs",
                    side_effect=lambda **kwargs: self._admission(**kwargs).inputs_result.model_copy(
                        update={
                            "backup_record_id": "fixture-logical-backup",
                            "source_git_ref": HEAD,
                        }
                    ),
                )
            )

        def logical(**kwargs: Any) -> OdooProdBackupGateResult:
            record_id = kwargs["request"].backup_record_id or "fixture-logical-backup"
            status: Literal["pass", "fail"] = "pass"
            self.logical_ids.append(record_id)
            self.store.write_backup_gate_record(
                BackupGateRecord(
                    record_id=record_id,
                    context=CONTEXT,
                    instance="prod",
                    source=BACKUP_GATE_SOURCE,
                    status=status,
                    created_at=self.original.updated_at,
                    evidence={"snapshot": "fixture-snapshot"},
                )
            )
            return OdooProdBackupGateResult(
                context=CONTEXT,
                instance="prod",
                backup_record_id=record_id,
                backup_status=status,
            )

        stack.enter_context(
            patch(
                "control_plane.workflows.odoo_prod_promotion_run.execute_odoo_prod_backup_gate",
                side_effect=logical,
            )
        )
        stack.enter_context(
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.build_odoo_stable_target_replacement_plan",
                side_effect=lambda **_kwargs: self.plan,
            )
        )
        stack.enter_context(
            patch.object(
                client_release_odoo_continuation,
                "build_odoo_stable_target_replacement_plan",
                side_effect=lambda **_kwargs: self.plan,
            )
        )
        stack.enter_context(
            patch(
                "control_plane.workflows.odoo_prod_promotion.execute_odoo_stable_target_replacement_apply",
                side_effect=partial(
                    execute_odoo_stable_target_replacement_apply,
                    dokploy_request=lambda *_args, **_kwargs: self.fail("unexpected provider call"),
                ),
            )
        )
        return stack

    def refuse_original(self) -> None:
        with self.providers():
            result = run_odoo_stable_operation_worker_once(
                record_store=self.store,
                control_plane_root_path=self.root,
                lease_owner="fixture-release",
            )
        self.assertTrue(result.terminal_write_committed)
        self.failed = self.store.read_odoo_prod_promotion_operation_record(self.operation_id)
        self.assertEqual(self.failed.status, "fail", self.failed.error_message)
        self.assertIsNotNone(self.failed.result)
        assert self.failed.result is not None
        self.promotion = self.store.read_promotion_record(self.failed.result.promotion_record_id)
        self.assertEqual(
            self.promotion.backup_gate.evidence.get("infrastructure_provider_effects_status"),
            "not_started",
        )
        self.assertFalse(self.promotion.deployment_record_id)

    def fail_before_result(self, *, decision_inputs: bool = False) -> None:
        with (
            self.providers(decision_inputs=decision_inputs),
            patch(
                "control_plane.workflows.odoo_prod_promotion.accepted_release_source",
                side_effect=click.ClickException("A pre-result failure, as on 2026-12-08."),
            ),
        ):
            result = run_odoo_stable_operation_worker_once(
                record_store=self.store,
                control_plane_root_path=self.root,
                lease_owner="fixture-release",
            )
        self.assertTrue(result.terminal_write_committed)
        self.failed = self.store.read_odoo_prod_promotion_operation_record(self.operation_id)
        self.assertEqual(self.failed.status, "fail", self.failed.error_message)
        self.assertIsNone(self.failed.result)
        self.assertEqual(self.failed.checkpoints[-1].phase, "promotion_started")

    def stop_at_logical_backup(self, *, attempt: int = 1) -> None:
        """Record an attempt stopped at the in-guest logical backup releases used to take."""
        self.fail_before_result(decision_inputs=True)
        phases = [checkpoint.phase for checkpoint in self.failed.checkpoints]
        validated = self.failed.checkpoints[: phases.index("validated") + 1]
        self.store.write_backup_gate_record(
            BackupGateRecord(
                record_id="fixture-logical-backup",
                context=CONTEXT,
                instance="prod",
                source=BACKUP_GATE_SOURCE,
                status="fail",
                created_at=self.failed.updated_at,
            )
        )
        self.failed = self.failed.model_copy(
            update={
                "attempt": attempt,
                "error_code": "promotion_fail",
                "checkpoints": (
                    *validated,
                    OdooProdPromotionCheckpoint(
                        phase="logical_backup_started", recorded_at=validated[-1].recorded_at
                    ),
                ),
                "result": OdooProdPromotionRunResult(
                    context=CONTEXT,
                    from_instance="testing",
                    to_instance="prod",
                    request_id=self.failed.request.request_id,
                    run_status="fail",
                    input_status="ready",
                    backup_status="fail",
                    artifact_id=self.accepted.checklist.candidate.artifact_id,
                    source_git_ref=self.accepted.checklist.candidate.source_commit,
                    backup_record_id="fixture-logical-backup",
                    infrastructure_backup_record_id=self.failed.request.infrastructure_backup_record_id,
                    error_message="Fictional logical backup timeout",
                ),
            }
        )
        self.store.write_odoo_prod_promotion_operation_record(self.failed)

    def deliver_continued_promotion(self) -> None:
        with patch(
            "control_plane.workflows.odoo_prod_promotion.execute_odoo_stable_target_replacement_apply",
            side_effect=self.deploy,
        ) as dispatch:
            progressed = run_odoo_stable_operation_worker_once(
                record_store=self.store,
                control_plane_root_path=self.root,
                lease_owner="fixture-continuation",
            )
            self.assertTrue(progressed.terminal_write_committed)
            self.assertEqual(dispatch.call_count, 1)
        completed = self.store.read_odoo_prod_promotion_operation_record(self.operation_id)
        self.assertEqual(completed.status, "pass", completed.error_message)
        run = read_client_release_run(
            store=self.store,
            profile=self.store.read_product_profile_record(PRODUCT),
            decision=self.accepted,
        )
        assert run is not None
        self.assertEqual(run.state, "passed")

    def ready_plan(self) -> None:
        self.plan = self.plan.model_copy(
            update={
                "plan_status": "ready",
                "blockers": (),
                "blocker_codes": (),
                "blocker_keys": {},
                "expected_source_git_ref": HEAD,
                "current_target": OdooStableTargetRuntimeSnapshot(
                    target_id="fixture-target",
                    target_type="compose",
                    target_name="example-prod",
                    runtime_identity_present=True,
                    runtime_identity_deployment_record_id="deployment-prod-1",
                ),
            }
        )

    def app(self) -> FastAPI:
        return create_launchplane_fastapi_app(
            verifier=_RejectingVerifier(),
            bearer_identity_config=BearerIdentityConfig(
                terminal_agent_token="fictional-director-token",
                terminal_agent_subject="fictional-director",
                terminal_agent_token_label="fictional-director",
            ),
            authz_policy=LaunchplaneAuthzPolicy(),
            record_store_factory=lambda: self.store,
            control_plane_root_path=self.root,
        )

    async def continuation(
        self, body: dict[str, object], *, authenticated: bool = True
    ) -> Response:
        return await request(
            self.app(),
            "POST",
            f"/v1/products/{PRODUCT}/releases/{self.accepted.record_id}/backup-continuation",
            headers={"Authorization": "Bearer fictional-director-token"} if authenticated else {},
            payload=body,
        )

    async def reviewed_body(self) -> dict[str, object]:
        self.ready_plan()
        body: dict[str, object] = {"reason": "Fictional original admission refusal was repaired"}
        response = await self.continuation(body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "ready")
        self.assertEqual(
            self.store.read_odoo_prod_promotion_operation_record(self.operation_id), self.failed
        )
        return {**body, "apply": True, "expected_digest": response.json()["review_digest"]}

    def deploy(self, **kwargs: Any) -> OdooStableTargetReplacementApplyResult:
        kwargs["provider_effect_checkpoint"](TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE)
        deployment = _deployment("fixture-continued-deployment", "artifact-testing")
        deployment.destination_health = HealthcheckEvidence(
            verified=True,
            status="pass",
            urls=("https://fixture.invalid/health",),
            timeout_seconds=30,
        )
        self.store.write_deployment_record(deployment)
        return OdooStableTargetReplacementApplyResult(
            product=PRODUCT,
            context=CONTEXT,
            instance="prod",
            strategy="recreate-in-place",
            artifact_id="artifact-testing",
            deployment_record_id=deployment.record_id,
            deploy_status="pass",
            post_deploy_status="pass",
            health_status="pass",
        )

    def move_testing_past_the_acceptance(self) -> None:
        testing = self.store.read_release_tuple_record(context_name=CONTEXT, channel_name="testing")
        self.store.write_release_tuple_record(
            testing.model_copy(
                update={"artifact_id": "artifact-prod", "repo_shas": {"example/site": BASE}}
            )
        )

    def run_accepted_promotion(self) -> tuple[OdooProdPromotionOperationRecord, int]:
        with (
            self.providers(decision_inputs=True),
            patch(
                "control_plane.workflows.odoo_prod_promotion.execute_odoo_stable_target_replacement_apply",
                side_effect=self.deploy,
            ) as dispatch,
        ):
            ran = run_odoo_stable_operation_worker_once(
                record_store=self.store,
                control_plane_root_path=self.root,
                lease_owner="fixture-release",
            )
        self.assertTrue(ran.terminal_write_committed)
        return (
            self.store.read_odoo_prod_promotion_operation_record(self.operation_id),
            dispatch.call_count,
        )

    def test_a_merge_after_acceptance_promotes_the_accepted_build_without_github(self) -> None:
        from control_plane.workflows.odoo_prod_promotion_run import (
            admit_odoo_prod_promotion_run,
        )

        self.setUp(queue_promotion=False)
        self.ready_plan()
        self.move_testing_past_the_acceptance()
        with (
            self.providers(decision_inputs=True),
            patch(
                "control_plane.client_release.admit_odoo_prod_promotion_run",
                side_effect=admit_odoo_prod_promotion_run,
            ),
        ):
            (self.operation_id,) = self.advance()
        promoted, dispatched = self.run_accepted_promotion()
        self.assertEqual(promoted.status, "pass", promoted.error_message)
        self.assertEqual(dispatched, 1)
        self.assertEqual(self.logical_ids, [])
        assert promoted.result is not None
        capture = promoted.request.infrastructure_backup_record_id
        self.assertEqual(promoted.result.backup_record_id, capture)
        self.assertEqual(
            self.store.read_promotion_record(promoted.result.promotion_record_id).backup_record_id,
            capture,
        )
        production = self.store.read_release_tuple_record(context_name=CONTEXT, channel_name="prod")
        self.assertEqual(production.artifact_id, self.accepted.checklist.candidate.artifact_id)
        self.assertEqual(production.repo_shas, {"tenant-example-site": HEAD})
        self.assertEqual(production.promoted_from_channel, "testing")
        self.assertEqual(
            self.store.read_release_tuple_record(
                context_name=CONTEXT, channel_name="testing"
            ).artifact_id,
            "artifact-prod",
        )
        run = read_client_release_run(
            store=self.store,
            profile=self.store.read_product_profile_record(PRODUCT),
            decision=self.accepted,
        )
        assert run is not None
        self.assertEqual(run.state, "passed")

    def test_an_accepted_release_still_refuses_on_its_live_checks_before_any_effect(self) -> None:
        from control_plane.contracts.odoo_instance_override_record import (
            OdooInstanceOverrideRecord,
        )
        from tests.test_odoo_website_settings import intent

        unqualified = self.store.read_deployment_record("deployment-testing-1")
        changes: dict[str, Callable[[], object]] = {
            "production": lambda: self.set_prod("artifact-other"),
            "decision": lambda: self.store.write_release_review_decision_record(
                self.accepted.model_copy(
                    update={"record_id": "decision-newer", "decided_at": "2026-09-23T09:00:00Z"}
                )
            ),
            "hold": lambda: self.switch("held"),
            "settings": lambda: self.store.write_odoo_instance_override_record(
                OdooInstanceOverrideRecord(
                    context=CONTEXT,
                    instance="prod",
                    website_settings=intent().model_copy(update={"artifact_id": "artifact-prod"}),
                    updated_at="2026-09-23T09:00:00Z",
                )
            ),
            "qualification": lambda: self.store.write_deployment_record(
                unqualified.model_copy(
                    update={"deploy": unqualified.deploy.model_copy(update={"status": "fail"})}
                )
            ),
            "later qualification": lambda: self.store.write_deployment_record(
                unqualified.model_copy(
                    update={
                        "deploy": unqualified.deploy.model_copy(
                            update={"finished_at": "2026-09-23T09:00:00Z"}
                        )
                    }
                )
            ),
            "other commit": lambda: self.store.write_deployment_record(
                unqualified.model_copy(update={"source_git_ref": "c" * 40})
            ),
            "repository": lambda: self.store.write_product_profile_record(
                self.store.read_product_profile_record(PRODUCT).model_copy(
                    update={"repository": "example/other-site"}
                )
            ),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                self.setUp()
                self.ready_plan()
                self.move_testing_past_the_acceptance()
                unqualified = self.store.read_deployment_record("deployment-testing-1")
                change()
                refused, dispatched = self.run_accepted_promotion()
                self.assertEqual(refused.status, "fail")
                self.assertIn(
                    {
                        "production": "no longer covers",
                        "decision": "no longer covers",
                        "hold": "no longer covers",
                        "settings": "no longer approved",
                        "qualification": "no recorded testing qualification",
                        "later qualification": "no recorded testing qualification",
                        "other commit": "no recorded testing qualification",
                        "repository": "no longer covers",
                    }[name],
                    refused.error_message,
                )
                self.assertEqual(dispatched, 0)
                self.assertFalse(odoo_release_wrote_production(refused))
                self.assertEqual(
                    self.store.read_release_tuple_record(
                        context_name=CONTEXT, channel_name="prod"
                    ).artifact_id,
                    "artifact-other" if name == "production" else "artifact-prod",
                )

    async def test_proved_original_pre_dispatch_refusal_can_continue_the_same_acceptance(
        self,
    ) -> None:
        self.refuse_original()
        run = read_client_release_run(
            store=self.store,
            profile=self.store.read_product_profile_record(PRODUCT),
            decision=self.accepted,
        )
        assert run is not None
        self.assertEqual(run.state, "stopped")
        self.assertEqual(self.advance(), ())
        with self.providers():
            body = await self.reviewed_body()
            denied = await self.continuation(body, authenticated=False)
            self.assertIn(denied.status_code, (401, 403))
            applied = await self.continuation(body)
            self.assertEqual(applied.status_code, 200, applied.text)
            self.assertEqual(applied.json()["status"], "queued")
            pending = self.store.read_odoo_prod_promotion_operation_record(self.operation_id)
            self.assertEqual(pending.status, "pending")
            self.assertEqual(pending.previous_attempt, self.failed)
            self.assertEqual(pending.previous_promotion, self.promotion)
            self.assertEqual(pending.request, self.original.request)
            self.assertEqual(pending.authorization, self.original.authorization)
            self.assertEqual(pending.idempotency_key, self.original.idempotency_key)
            self.assertEqual(
                self.store.read_promotion_record(self.promotion.record_id), self.promotion
            )
            with patch(
                "control_plane.workflows.odoo_prod_promotion.execute_odoo_stable_target_replacement_apply",
                side_effect=self.deploy,
            ) as dispatch:
                progressed = run_odoo_stable_operation_worker_once(
                    record_store=self.store,
                    control_plane_root_path=self.root,
                    lease_owner="fixture-continuation",
                )
                self.assertTrue(progressed.terminal_write_committed)
                self.assertEqual(self.advance(), ())
                again = run_odoo_stable_operation_worker_once(
                    record_store=self.store,
                    control_plane_root_path=self.root,
                    lease_owner="fixture-replay",
                )
                self.assertFalse(again.operation_id)
                self.assertEqual(dispatch.call_count, 1)
            completed = self.store.read_odoo_prod_promotion_operation_record(self.operation_id)
            self.assertEqual(completed.status, "pass", completed.error_message)
            self.assertEqual(completed.previous_attempt, self.failed)
            self.assertEqual(
                self.store.read_promotion_record(self.promotion.record_id), self.promotion
            )
            run = read_client_release_run(
                store=self.store,
                profile=self.store.read_product_profile_record(PRODUCT),
                decision=self.accepted,
            )
            assert run is not None
            self.assertEqual(run.state, "passed")
            replayed = await self.continuation(body)
            self.assertEqual(replayed.status_code, 200, replayed.text)
            self.assertEqual(replayed.json()["status"], "replayed")
            self.assertEqual(
                self.store.read_odoo_prod_promotion_operation_record(self.operation_id), completed
            )

    async def test_promotion_stopped_before_its_result_continues_the_same_acceptance(
        self,
    ) -> None:
        self.fail_before_result()
        self.assertEqual(self.advance(), ())
        with self.providers():
            body = await self.reviewed_body()
            applied = await self.continuation(body)
            self.assertEqual(applied.status_code, 200, applied.text)
            self.assertEqual(applied.json()["status"], "queued")
            pending = self.store.read_odoo_prod_promotion_operation_record(self.operation_id)
            self.assertEqual(pending.status, "pending")
            self.assertEqual(pending.previous_attempt, self.failed)
            self.assertIsNone(pending.previous_promotion)
            self.assertEqual(pending.authorization, self.original.authorization)
            self.deliver_continued_promotion()
            replayed = await self.continuation(body)
            self.assertEqual(replayed.json()["status"], "replayed")

    async def test_a_stopped_release_continues_its_accepted_build_after_testing_moved(
        self,
    ) -> None:
        self.fail_before_result()
        self.move_testing_past_the_acceptance()
        await self.continue_with_decision_inputs()
        self.assertEqual(
            self.store.read_release_tuple_record(
                context_name=CONTEXT, channel_name="prod"
            ).artifact_id,
            self.accepted.checklist.candidate.artifact_id,
        )

    async def continue_with_decision_inputs(self) -> None:
        with self.providers(decision_inputs=True):
            body = await self.reviewed_body()
            applied = await self.continuation(body)
            self.assertEqual(applied.status_code, 200, applied.text)
            self.assertEqual(applied.json()["status"], "queued")
            self.deliver_continued_promotion()

    async def test_a_promotion_stopped_at_its_logical_backup_continues_the_same_acceptance(
        self,
    ) -> None:
        self.stop_at_logical_backup()
        await self.continue_with_decision_inputs()
        self.assertEqual(self.logical_ids, [])
        self.assertEqual(
            self.store.read_release_tuple_record(
                context_name=CONTEXT, channel_name="prod"
            ).artifact_id,
            self.accepted.checklist.candidate.artifact_id,
        )

    async def test_a_logical_backup_stop_with_any_sign_of_a_deploy_still_refuses(self) -> None:
        self.stop_at_logical_backup()
        assert self.failed.result is not None
        result = self.failed.result
        logical = self.store.read_backup_gate_record("fixture-logical-backup")
        changes: dict[str, Callable[[], object]] = {
            "deployment": lambda: self.store.write_odoo_prod_promotion_operation_record(
                self.failed.model_copy(
                    update={"result": result.model_copy(update={"deployment_record_id": "x"})}
                )
            ),
            "promotion": lambda: self.store.write_odoo_prod_promotion_operation_record(
                self.failed.model_copy(
                    update={"result": result.model_copy(update={"promotion_status": "fail"})}
                )
            ),
            "passing backup": lambda: self.store.write_backup_gate_record(
                logical.model_copy(update={"status": "pass", "evidence": {"snapshot": "x"}})
            ),
        }
        with self.providers(decision_inputs=True):
            self.ready_plan()
            for name, change in changes.items():
                with self.subTest(change=name):
                    change()
                    refused = await self.continuation({"reason": "Fictional logical backup stop"})
                    self.assertEqual(refused.status_code, 409, refused.text)
                    self.store.write_odoo_prod_promotion_operation_record(self.failed)
                    self.store.write_backup_gate_record(logical)

    async def test_aged_out_backup_is_recaptured_before_the_original_promotion_continues(
        self,
    ) -> None:
        from tests.test_generic_web_client_release import expired_backup_clock

        self.fail_before_result()
        with self.providers():
            self.ready_plan()
            body: dict[str, object] = {"reason": "Fictional backup aged out"}
            with expired_backup_clock(self.store, self.backup_id):
                reviewed = await self.continuation(body)
                self.assertEqual(reviewed.status_code, 200, reviewed.text)
                self.assertEqual(reviewed.json()["operation_id"], self.backup_id)
                body = {**body, "apply": True, "expected_digest": reviewed.json()["review_digest"]}
                applied = await self.continuation(body)
                self.assertEqual(applied.json()["status"], "queued", applied.text)
            self.assertEqual(
                self.store.read_verireel_prod_backup_gate_operation_record(self.backup_id).status,
                "pending",
            )
            self.assertEqual(
                self.store.read_odoo_prod_promotion_operation_record(self.operation_id), self.failed
            )
            self.capture_backup()
            self.assertEqual(self.advance(), (self.operation_id,))
            pending = self.store.read_odoo_prod_promotion_operation_record(self.operation_id)
            self.assertEqual(pending.status, "pending")
            self.assertEqual(pending.previous_attempt, self.failed)
            self.assertEqual(pending.authorization, self.original.authorization)
            self.deliver_continued_promotion()
            replayed = await self.continuation(body)
            self.assertEqual(replayed.json()["status"], "replayed")

    async def test_a_logical_backup_stop_at_its_attempt_limit_recaptures_and_promotes_once(
        self,
    ) -> None:
        from tests.test_generic_web_client_release import expired_backup_clock

        self.stop_at_logical_backup(attempt=DEFAULT_ODOO_STABLE_WORKER_MAX_ATTEMPTS)
        with self.providers(decision_inputs=True):
            self.ready_plan()
            body: dict[str, object] = {"reason": "Fictional backup aged out at the attempt limit"}
            with expired_backup_clock(self.store, self.backup_id):
                reviewed = await self.continuation(body)
                self.assertEqual(reviewed.status_code, 200, reviewed.text)
                self.assertEqual(reviewed.json()["operation_id"], self.backup_id)
                applied = await self.continuation(
                    {**body, "apply": True, "expected_digest": reviewed.json()["review_digest"]}
                )
                self.assertEqual(applied.json()["status"], "queued", applied.text)
            self.capture_backup()
            self.assertEqual(self.advance(), (self.operation_id,))
            pending = self.store.read_odoo_prod_promotion_operation_record(self.operation_id)
            self.assertEqual(pending.previous_attempt, self.failed)
            self.assertEqual(pending.attempt, 0)
            self.deliver_continued_promotion()
        self.assertEqual(self.logical_ids, [])

    async def test_a_refused_promotion_continues_after_its_gating_capture_is_retaken(
        self,
    ) -> None:
        from tests.test_generic_web_client_release import expired_backup_clock

        self.refuse_original()
        assert self.failed.result is not None
        self.assertEqual(
            self.failed.result.backup_record_id,
            self.original.request.infrastructure_backup_record_id,
        )
        with self.providers():
            self.ready_plan()
            body: dict[str, object] = {"reason": "Fictional capture aged out after a refusal"}
            with expired_backup_clock(self.store, self.backup_id):
                reviewed = await self.continuation(body)
                self.assertEqual(reviewed.json()["operation_id"], self.backup_id, reviewed.text)
                applied = await self.continuation(
                    {**body, "apply": True, "expected_digest": reviewed.json()["review_digest"]}
                )
                self.assertEqual(applied.json()["status"], "queued", applied.text)
            await asyncio.sleep(1.1)
            self.capture_backup()
            self.assertEqual(self.advance(), (self.operation_id,))
            self.deliver_continued_promotion()

    def test_only_a_client_accepted_in_place_release_skips_its_logical_backup(self) -> None:
        from control_plane.contracts.release_review import AbsentProduction
        from control_plane.workflows.odoo_prod_promotion import (
            infrastructure_capture_is_release_backup,
        )

        capture = self.original.request.infrastructure_backup_record_id
        first = self.accepted.model_copy(
            update={
                "checklist": self.accepted.checklist.model_copy(
                    update={"production": AbsentProduction.model_construct()}
                )
            }
        )
        self.assertTrue(
            infrastructure_capture_is_release_backup(
                self.accepted, cutover=False, infrastructure_backup_record_id=capture
            )
        )
        for name, release, cutover in (
            ("hotfix", self.accepted.model_copy(update={"decision": "temporary_hotfix"}), False),
            ("override", self.accepted.model_copy(update={"decision": "overridden"}), False),
            ("first release", first, False),
            ("two-slot", self.accepted, True),
        ):
            with self.subTest(name):
                self.assertFalse(
                    infrastructure_capture_is_release_backup(
                        release, cutover=cutover, infrastructure_backup_record_id=capture
                    )
                )

    def written_replacement(
        self, record_id: str, artifact_id: str, *, passed: bool
    ) -> Callable[..., OdooStableTargetReplacementApplyResult]:
        def replace(**kwargs: Any) -> OdooStableTargetReplacementApplyResult:
            kwargs["provider_effect_checkpoint"](TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE)
            deployment = _deployment(record_id, artifact_id, passed=passed)
            deployment.resolved_target = ResolvedTargetEvidence(
                target_id="fixture-target", target_type="compose", target_name="example-prod"
            )
            if passed:
                deployment.destination_health = HealthcheckEvidence(
                    verified=True,
                    status="pass",
                    urls=("https://fixture.invalid/health",),
                    timeout_seconds=30,
                )
                self.set_prod(artifact_id)
            self.store.write_deployment_record(deployment)
            status: Literal["pass", "fail"] = "pass" if passed else "fail"
            return OdooStableTargetReplacementApplyResult(
                product=PRODUCT,
                context=CONTEXT,
                instance="prod",
                strategy="recreate-in-place",
                artifact_id=artifact_id,
                deployment_record_id=deployment.record_id,
                deploy_status=status,
                post_deploy_status=status,
                health_status="pass" if passed else "skipped",
                canonical_status="pass" if passed else "skipped",
                logo_status="pass" if passed else "skipped",
            )

        return replace

    def run_written_attempt_and_its_recovery(self) -> None:
        with (
            self.providers(decision_inputs=True),
            patch(
                "control_plane.workflows.odoo_prod_promotion.execute_odoo_stable_target_replacement_apply",
                side_effect=self.written_replacement(
                    "fixture-written-deployment", "artifact-testing", passed=False
                ),
            ),
        ):
            run_odoo_stable_operation_worker_once(
                record_store=self.store,
                control_plane_root_path=self.root,
                lease_owner="fixture-release",
            )
        self.written = self.store.read_odoo_prod_promotion_operation_record(self.operation_id)
        self.assertEqual(self.written.status, "fail", self.written.error_message)
        self.assertTrue(odoo_release_wrote_production(self.written))
        (recovery,) = self.store.list_odoo_prod_rollback_operation_records(product=PRODUCT)
        self.recovery_id = recovery.operation_id
        self.run_recovery(passed=False, record_id="fixture-failed-recovery-deployment")
        self.failed_recovery = self.store.read_odoo_prod_rollback_operation_record(self.recovery_id)
        self.assertEqual(self.failed_recovery.status, "fail", self.failed_recovery.error_message)

    def run_recovery(self, *, passed: bool, record_id: str) -> None:
        with (
            self.providers(decision_inputs=True),
            patch(
                "control_plane.workflows.odoo_prod_rollback.execute_odoo_stable_target_replacement_apply",
                side_effect=self.written_replacement(record_id, "artifact-prod", passed=passed),
            ),
        ):
            run_odoo_stable_operation_worker_once(
                record_store=self.store,
                control_plane_root_path=self.root,
                lease_owner="fixture-recovery",
            )

    async def reviewed_apply(self, reason: str, operation_id: str) -> None:
        body: dict[str, object] = {"reason": reason}
        reviewed = await self.continuation(body)
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertEqual(reviewed.json()["operation_id"], operation_id)
        applied = await self.continuation(
            {**body, "apply": True, "expected_digest": reviewed.json()["review_digest"]}
        )
        self.assertEqual(applied.json()["status"], "queued", applied.text)

    async def test_a_written_release_whose_recovery_failed_recovers_then_continues_once(
        self,
    ) -> None:
        await self.continue_after_recovery()
        with self.providers(decision_inputs=True):
            self.deliver_continued_promotion()

    async def test_a_continued_release_that_fails_again_gets_its_own_recovery(self) -> None:
        await self.continue_after_recovery()
        with (
            self.providers(decision_inputs=True),
            patch(
                "control_plane.workflows.odoo_prod_promotion.execute_odoo_stable_target_replacement_apply",
                side_effect=self.written_replacement(
                    "fixture-second-written-deployment", "artifact-testing", passed=False
                ),
            ),
        ):
            run_odoo_stable_operation_worker_once(
                record_store=self.store,
                control_plane_root_path=self.root,
                lease_owner="fixture-second-release",
            )
        recoveries = self.store.list_odoo_prod_rollback_operation_records(product=PRODUCT)
        self.assertEqual(len(recoveries), 2)
        second = next(item for item in recoveries if item.operation_id != self.recovery_id)
        self.assertEqual(second.status, "pending")
        self.assertEqual(
            self.store.read_odoo_prod_rollback_operation_record(self.recovery_id).status, "pass"
        )
        self.run_recovery(passed=True, record_id="fixture-second-recovered-deployment")
        assert self.plan.current_target is not None
        self.plan = self.plan.model_copy(
            update={
                "current_target": self.plan.current_target.model_copy(
                    update={
                        "runtime_identity_deployment_record_id": "fixture-second-recovered-deployment"
                    }
                )
            }
        )
        await asyncio.sleep(1.1)
        with self.providers(decision_inputs=True):
            await self.reviewed_apply("Fictional second continuation", self.backup_id)
            await asyncio.sleep(1.1)
            self.capture_backup()
            self.assertEqual(self.advance(), (self.operation_id,))
            self.deliver_continued_promotion()

    async def continue_after_recovery(self) -> None:
        self.run_written_attempt_and_its_recovery()
        self.ready_plan()
        await self.reviewed_apply("Fictional recovery stopped on a data step", self.recovery_id)
        resumed = self.store.read_odoo_prod_rollback_operation_record(self.recovery_id)
        self.assertEqual((resumed.status, resumed.attempt), ("pending", 0))
        self.assertEqual(resumed.previous_attempt, self.failed_recovery)
        self.run_recovery(passed=True, record_id="fixture-recovered-deployment")
        recovered = self.store.read_odoo_prod_rollback_operation_record(self.recovery_id)
        self.assertEqual(recovered.status, "pass", recovered.error_message)
        assert self.plan.current_target is not None
        self.plan = self.plan.model_copy(
            update={
                "current_target": self.plan.current_target.model_copy(
                    update={"runtime_identity_deployment_record_id": "fixture-recovered-deployment"}
                )
            }
        )
        with self.providers(decision_inputs=True):
            await self.reviewed_apply("Fictional release continues after recovery", self.backup_id)
            await asyncio.sleep(1.1)
            self.capture_backup()
            self.assertEqual(self.advance(), (self.operation_id,))
            pending = self.store.read_odoo_prod_promotion_operation_record(self.operation_id)
            self.assertEqual(pending.previous_attempt, self.written)
            self.assertFalse(odoo_release_wrote_production(pending))

    async def test_a_held_release_still_recovers_but_a_recovery_continues_only_once(
        self,
    ) -> None:
        self.run_written_attempt_and_its_recovery()
        self.switch("held")
        self.ready_plan()
        await self.reviewed_apply("Fictional recovery while releases are held", self.recovery_id)
        self.run_recovery(passed=False, record_id="fixture-second-failed-recovery")
        again = self.store.read_odoo_prod_rollback_operation_record(self.recovery_id)
        self.assertEqual(again.status, "fail")
        refused = await self.continuation({"reason": "Fictional second recovery retry"})
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(
            self.store.read_odoo_prod_rollback_operation_record(self.recovery_id), again
        )

    async def test_a_newer_decision_stops_the_old_release_recovery(self) -> None:
        self.run_written_attempt_and_its_recovery()
        self.store.write_release_review_decision_record(
            decision(self.store, outcome="changes_requested", date="2026-09-23T05:00:00Z")
        )
        self.ready_plan()
        refused = await self.continuation({"reason": "Fictional superseded recovery"})
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(
            self.store.read_odoo_prod_rollback_operation_record(self.recovery_id),
            self.failed_recovery,
        )

    async def test_a_recovery_with_an_unknown_outcome_never_continues(self) -> None:
        self.run_written_attempt_and_its_recovery()
        self.store.write_odoo_prod_rollback_operation_record(
            self.failed_recovery.model_copy(
                update={
                    "status": "reconciliation_required",
                    "phase": self.failed_recovery.checkpoints[-1].phase,
                    "finished_at": "",
                    "lease_owner": "",
                    "lease_expires_at": "",
                    "heartbeat_at": "",
                    "result": None,
                    "error_code": "operation_reconciliation_required",
                    "error_message": "Fictional lost recovery response.",
                }
            )
        )
        self.ready_plan()
        refused = await self.continuation({"reason": "Fictional unknown recovery"})
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(
            self.store.read_odoo_prod_rollback_operation_record(self.recovery_id).status,
            "reconciliation_required",
        )

    async def test_one_recapture_continues_the_original_promotion_only_once(self) -> None:
        from tests.test_generic_web_client_release import expired_backup_clock

        self.fail_before_result()
        with self.providers():
            self.ready_plan()
            body: dict[str, object] = {"reason": "Fictional backup aged out"}
            with expired_backup_clock(self.store, self.backup_id):
                reviewed = await self.continuation(body)
                applied = await self.continuation(
                    {**body, "apply": True, "expected_digest": reviewed.json()["review_digest"]}
                )
                self.assertEqual(applied.json()["status"], "queued", applied.text)
            self.capture_backup()
            self.assertEqual(self.advance(), (self.operation_id,))
            self.fail_before_result()
            self.assertEqual(self.advance(), ())
            self.assertEqual(
                self.store.read_odoo_prod_promotion_operation_record(self.operation_id).status,
                "fail",
            )

    async def test_apply_makes_no_live_or_second_connection_reads_under_its_locks(self) -> None:
        self.fail_before_result()
        held = False
        under_locks: list[str] = []
        store = self.store
        lock = store._lock_product_authority_bundle_write
        continue_locked = store.continue_pre_effect_odoo_promotion_operation

        def locking(session: Any) -> None:
            nonlocal held
            held = True
            lock(session)

        def continuing(**kwargs: Any) -> bool:
            nonlocal held
            try:
                return continue_locked(**kwargs)
            finally:
                held = False

        def watched(name: str) -> Callable[..., Any]:
            real = getattr(client_release_odoo_continuation, name)

            def call(*args: Any, **kwargs: Any) -> Any:
                if held:
                    under_locks.append(name)
                return real(*args, **kwargs)

            return call

        with self.providers():
            body = await self.reviewed_body()
            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(store, "_lock_product_authority_bundle_write", locking)
                )
                stack.enter_context(
                    patch.object(store, "continue_pre_effect_odoo_promotion_operation", continuing)
                )
                for target in (
                    "read_status",
                    "_require_current_release",
                    "require_release_window",
                    "admit_odoo_prod_promotion_run",
                    "qualified_current_odoo_target",
                ):
                    stack.enter_context(
                        patch.object(client_release_odoo_continuation, target, watched(target))
                    )
                applied = await self.continuation(body)
        self.assertEqual(applied.json()["status"], "queued", applied.text)
        self.assertEqual(under_locks, [])

    async def test_stop_before_result_with_any_possible_effect_still_refuses(self) -> None:
        self.fail_before_result()
        with self.providers():
            self.ready_plan()
            reason: dict[str, object] = {"reason": "Fictional checklist read recovered"}
            for changed in (
                self.failed.model_copy(
                    update={
                        "checkpoints": (
                            *self.failed.checkpoints[:-1],
                            OdooProdPromotionCheckpoint(
                                phase="promotion_started",
                                recorded_at=self.failed.finished_at,
                                evidence={"production_write_started": "true"},
                            ),
                        )
                    }
                ),
                self.failed.model_copy(update={"checkpoints": self.failed.checkpoints[:-1]}),
                self.failed.model_copy(update={"error_code": "authorization_denied"}),
            ):
                self.store.write_odoo_prod_promotion_operation_record(changed)
                refused = await self.continuation(reason)
                self.assertEqual(refused.status_code, 409, refused.text)
                self.assertEqual(
                    refused.json()["error"]["code"], "odoo_original_effects_not_proven_absent"
                )
            self.store.write_odoo_prod_promotion_operation_record(self.failed)
            self.store.write_promotion_record(
                PromotionRecord(
                    record_id="promotion-fixture-consumer",
                    backup_record_id="fixture-consumer-logical-backup",
                    artifact_identity=ArtifactIdentityReference(artifact_id="artifact-testing"),
                    context=CONTEXT,
                    from_instance="testing",
                    to_instance="prod",
                    deploy=_deployment("deployment-fixture-consumer", "artifact-testing").deploy,
                    backup_gate=BackupGateEvidence(
                        status="pass",
                        evidence={
                            "infrastructure_backup_record_id": (
                                self.original.request.infrastructure_backup_record_id
                            )
                        },
                    ),
                )
            )
            refused = await self.continuation(reason)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(
                self.store.read_odoo_prod_promotion_operation_record(self.operation_id),
                self.failed,
            )

    async def test_changed_current_release_or_review_inputs_refuse_without_requeue(self) -> None:
        self.refuse_original()
        profile = self.store.read_product_profile_record(PRODUCT)
        testing = self.store.read_release_tuple_record(context_name=CONTEXT, channel_name="testing")
        with self.providers():
            body = await self.reviewed_body()
            ready = self.plan
            ready_target = ready.current_target
            assert ready_target is not None
            foreign_target = ready_target.model_copy(update={"target_id": "foreign-target"})
            mutations: dict[str, Callable[[], object]] = {
                "hold": lambda: self.switch("held"),
                "client": lambda: self.store.write_product_profile_record(
                    profile.model_copy(
                        update={"owner": profile.owner.model_copy(update={"github_id": "9002"})}
                    )
                ),
                "production": lambda: self.set_prod("artifact-testing"),
                "target": lambda: setattr(
                    self,
                    "plan",
                    ready.model_copy(update={"current_target": foreign_target}),
                ),
                "readiness": lambda: setattr(
                    self, "plan", ready.model_copy(update={"plan_status": "blocked"})
                ),
                "key": lambda: self.store.write_odoo_prod_promotion_operation_record(
                    self.failed.model_copy(update={"idempotency_key": "unrelated-key"})
                ),
                "request": lambda: self.store.write_odoo_prod_promotion_operation_record(
                    self.failed.model_copy(update={"request_fingerprint": "0" * 64})
                ),
            }
            for name, mutate in mutations.items():
                with self.subTest(change=name):
                    mutate()
                    changed = self.store.read_odoo_prod_promotion_operation_record(
                        self.operation_id
                    )
                    refused = await self.continuation({"reason": body["reason"]})
                    self.assertEqual(refused.status_code, 409, refused.text)
                    expected = {
                        "hold": "release_acceptance_no_longer_current",
                        "client": "release_acceptance_no_longer_current",
                        "production": "backup_continuation_held",
                        "target": "odoo_current_target_or_plan_changed",
                        "readiness": "odoo_current_target_or_plan_changed",
                        "key": "odoo_original_effects_not_proven_absent",
                        "request": "odoo_original_effects_not_proven_absent",
                    }
                    self.assertEqual(refused.json()["error"]["code"], expected[name])
                    self.assertEqual(
                        self.store.read_odoo_prod_promotion_operation_record(self.operation_id),
                        changed,
                    )
                    self.store.write_product_profile_record(profile)
                    self.store.write_release_tuple_record(testing)
                    self.set_prod("artifact-prod")
                    self.store.write_odoo_prod_promotion_operation_record(self.failed)
                    self.plan = ready

    async def test_missing_unknown_partial_and_wrong_family_receipts_refuse(self) -> None:
        self.refuse_original()
        with self.providers():
            body = await self.reviewed_body()
            for value in (None, "unknown_after_failure"):
                promotion = self.promotion.model_copy(deep=True)
                if value is None:
                    promotion.backup_gate.evidence.pop("infrastructure_provider_effects_status")
                else:
                    promotion.backup_gate.evidence["infrastructure_provider_effects_status"] = value
                self.store.write_promotion_record(promotion)
                refused = await self.continuation({"reason": body["reason"]})
                self.assertEqual(refused.status_code, 409, refused.text)
                self.assertEqual(refused.json()["error"]["code"], "odoo_original_receipt_mismatch")
            self.store.write_promotion_record(self.promotion)
            assert self.failed.result is not None
            for index, changed in enumerate(
                (
                    self.failed.model_copy(
                        update={
                            "status": "reconciliation_required",
                            "finished_at": "",
                            "lease_owner": "",
                            "lease_expires_at": "",
                            "heartbeat_at": "",
                            "result": None,
                        }
                    ),
                    self.failed.model_copy(
                        update={
                            "checkpoints": (
                                *self.failed.checkpoints,
                                OdooProdPromotionCheckpoint(
                                    phase="promotion_started",
                                    recorded_at=self.failed.finished_at,
                                    evidence={"production_write_started": "true"},
                                ),
                            )
                        }
                    ),
                    self.failed.model_copy(
                        update={
                            "result": self.failed.result.model_copy(
                                update={
                                    "promotion_record_id": "replacement-operation-from-wrong-family"
                                }
                            )
                        }
                    ),
                )
            ):
                self.store.write_odoo_prod_promotion_operation_record(changed)
                refused = await self.continuation({"reason": body["reason"]})
                self.assertEqual(refused.status_code, 409, refused.text)
                self.assertEqual(
                    refused.json()["error"]["code"],
                    "backup_continuation_held"
                    if index == 2
                    else "odoo_original_effects_not_proven_absent",
                )
                self.assertEqual(
                    self.store.read_odoo_prod_promotion_operation_record(self.operation_id), changed
                )
            self.store.write_odoo_prod_promotion_operation_record(self.failed)

    async def test_newer_acceptance_never_continues_the_old_decision(self) -> None:
        self.refuse_original()
        with self.providers():
            body = await self.reviewed_body()
            newer = decision(self.store, date="2026-09-24T01:00:00Z").model_copy(
                update={"release_start": "promote"}
            )
            self.store.write_release_review_decision_record(newer)
            refused = await self.continuation(body)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(
                self.store.read_odoo_prod_promotion_operation_record(self.operation_id), self.failed
            )

    async def test_interrupted_apply_response_replays_the_original_after_restart(self) -> None:
        self.refuse_original()
        with self.providers():
            body = await self.reviewed_body()
            commit = self.store.continue_pre_effect_odoo_promotion_operation

            def lost_response(**kwargs: Any) -> bool:
                self.assertTrue(commit(**kwargs))
                raise ConnectionResetError("Fictional response was lost after commit")

            with patch.object(
                self.store,
                "continue_pre_effect_odoo_promotion_operation",
                side_effect=lost_response,
            ):
                with self.assertRaises(ConnectionResetError):
                    await self.continuation(body)
            url = self.store.database_url
            self.store.close()
            self.store = PostgresRecordStore(database_url=url)
            self.addCleanup(self.store.close)
            replayed = await self.continuation(body)
            self.assertEqual(replayed.status_code, 200, replayed.text)
            self.assertEqual(replayed.json()["status"], "replayed")
            pending = self.store.read_odoo_prod_promotion_operation_record(self.operation_id)
            self.assertEqual(pending.status, "pending")
            self.assertEqual(pending.previous_attempt, self.failed)

    async def test_apply_rechecks_changed_original_inside_its_atomic_boundary(self) -> None:
        self.refuse_original()
        with self.providers():
            body = await self.reviewed_body()
            commit = self.store.continue_pre_effect_odoo_promotion_operation
            changed = self.failed.model_copy(update={"error_message": "A newer original outcome"})

            def change_then_commit(**kwargs: Any) -> bool:
                self.store.write_odoo_prod_promotion_operation_record(changed)
                return commit(**kwargs)

            with patch.object(
                self.store,
                "continue_pre_effect_odoo_promotion_operation",
                side_effect=change_then_commit,
            ):
                refused = await self.continuation(body)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(
                self.store.read_odoo_prod_promotion_operation_record(self.operation_id), changed
            )

    async def test_active_original_lane_and_deploy_drain_keep_the_original_stopped(self) -> None:
        self.refuse_original()
        with self.providers():
            body = await self.reviewed_body()
            other = self.original.model_copy(
                update={
                    "operation_id": "fictional-overlapping-operation",
                    "created_at": datetime.now(UTC).isoformat(),
                }
            )
            self.store.write_odoo_prod_promotion_operation_record(other)
            refused = await self.continuation(body)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(
                self.store.read_odoo_prod_promotion_operation_record(self.operation_id), self.failed
            )
            self.store.write_odoo_prod_promotion_operation_record(
                other.model_copy(
                    update={
                        "status": "fail",
                        "phase": "failed",
                        "finished_at": datetime.now(UTC).isoformat(),
                        "error_message": "Fictional operation ended",
                    }
                )
            )
            prepare_drain(
                self.store,
                request_fingerprint="fixture-drain",
                target_type="compose",
                target_id="fixture-control",
                image_reference="fixture.invalid/control@sha256:" + "a" * 64,
                deployment_marker="fixture-drain",
            )
            refused = await self.continuation(body)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(
                self.store.read_odoo_prod_promotion_operation_record(self.operation_id), self.failed
            )

    async def test_changed_or_consumed_backup_never_resumes_but_an_aged_out_one_recaptures(
        self,
    ) -> None:
        from tests.test_generic_web_client_release import expired_backup_clock

        self.refuse_original()
        backup = self.store.read_backup_gate_record(
            self.original.request.infrastructure_backup_record_id
        )
        with self.providers():
            body = await self.reviewed_body()
            with expired_backup_clock(self.store, self.backup_id):
                recapture = await self.continuation({"reason": body["reason"]})
                self.assertEqual(recapture.json()["operation_id"], self.backup_id, recapture.text)
            for record in (
                backup.model_copy(update={"status": "fail"}),
                backup.model_copy(
                    update={"evidence": {**backup.evidence, "snapshot_name": "different-snapshot"}}
                ),
            ):
                self.store.write_backup_gate_record(record)
                refused = await self.continuation({"reason": body["reason"]})
                self.assertEqual(refused.status_code, 409, refused.text)
                self.store.write_backup_gate_record(backup)
            other = self.promotion.model_copy(
                deep=True, update={"record_id": "fictional-other-consumer"}
            )
            other.backup_gate.evidence.pop("infrastructure_provider_effects_status")
            self.store.write_promotion_record(other)
            refused = await self.continuation({"reason": body["reason"]})
            self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(
            self.store.read_odoo_prod_promotion_operation_record(self.operation_id), self.failed
        )

    async def test_target_changed_after_apply_refuses_before_the_workers_first_write(self) -> None:
        self.refuse_original()
        before = self.store.list_deployment_records()
        with self.providers():
            body = await self.reviewed_body()
            applied = await self.continuation(body)
            self.assertEqual(applied.status_code, 200, applied.text)
            target = self.plan.current_target
            assert target is not None
            self.plan = self.plan.model_copy(
                update={
                    "current_target": target.model_copy(
                        update={"target_id": "different-provider-target"}
                    )
                }
            )
            with patch(
                "control_plane.workflows.odoo_prod_promotion.execute_odoo_stable_target_replacement_apply",
                side_effect=self.deploy,
            ):
                result = run_odoo_stable_operation_worker_once(
                    record_store=self.store,
                    control_plane_root_path=self.root,
                    lease_owner="fixture-current-target",
                )
        self.assertTrue(result.terminal_write_committed)
        current = self.store.read_odoo_prod_promotion_operation_record(self.operation_id)
        self.assertEqual(current.status, "fail")
        self.assertEqual(current.previous_attempt, self.failed)
        assert current.result is not None
        refused_promotion = self.store.read_promotion_record(current.result.promotion_record_id)
        self.assertEqual(
            refused_promotion.backup_gate.evidence.get("infrastructure_provider_effects_status"),
            "not_started",
        )
        self.ready_plan()
        with self.providers():
            reviewed = await self.continuation({"reason": body["reason"]})
            self.assertEqual(reviewed.status_code, 200, reviewed.text)
            self.assertEqual(
                self.store.read_odoo_prod_promotion_operation_record(self.operation_id), current
            )
        self.assertEqual(self.store.list_deployment_records(), before)
        self.assertEqual(self.store.read_promotion_record(self.promotion.record_id), self.promotion)

    async def test_lost_response_after_a_continued_write_retains_unknown_effects_without_redispatch(
        self,
    ) -> None:
        self.refuse_original()
        effects: list[str] = []
        with self.providers():
            body = await self.reviewed_body()
            applied = await self.continuation(body)
            self.assertEqual(applied.status_code, 200, applied.text)

            def uncertain(**kwargs: Any) -> OdooStableTargetReplacementApplyResult:
                kwargs["provider_effect_checkpoint"](TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE)
                effects.append("fixture-dispatch")
                raise TimeoutError("Fictional provider response lost")

            with patch(
                "control_plane.workflows.odoo_prod_promotion.execute_odoo_stable_target_replacement_apply",
                side_effect=uncertain,
            ):
                with self.assertLogs(level="ERROR"):
                    result = run_odoo_stable_operation_worker_once(
                        record_store=self.store,
                        control_plane_root_path=self.root,
                        lease_owner="fixture-uncertain",
                    )
                self.assertTrue(result.terminal_write_committed)
                unknown = self.store.read_odoo_prod_promotion_operation_record(self.operation_id)
                self.assertEqual(unknown.status, "reconciliation_required")
                replayed = await self.continuation(body)
                self.assertEqual(replayed.status_code, 200, replayed.text)
                self.assertEqual(replayed.json()["status"], "replayed")
                self.assertEqual(self.advance(), ())
                run_odoo_stable_operation_worker_once(
                    record_store=self.store,
                    control_plane_root_path=self.root,
                    lease_owner="fixture-no-retry",
                )
        self.assertEqual(effects, ["fixture-dispatch"])
        self.assertEqual(
            self.store.read_odoo_prod_promotion_operation_record(self.operation_id), unknown
        )

    async def test_plan_drift_invalidates_an_old_review_but_allows_fresh_qualification(
        self,
    ) -> None:
        self.refuse_original()
        with self.providers():
            body = await self.reviewed_body()
            self.plan = self.plan.model_copy(
                update={"delivered_runtime_keys": ("NEW_RECORDED_SETTING",)}
            )
            refused = await self.continuation(body)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(refused.json()["error"]["code"], "backup_continuation_review_changed")
            reviewed = await self.continuation({"reason": body["reason"]})
            self.assertEqual(reviewed.status_code, 200, reviewed.text)
            self.assertEqual(
                self.store.read_odoo_prod_promotion_operation_record(self.operation_id), self.failed
            )

    def test_direct_failed_promotion_still_reports_attention_and_consumes_its_capture(self) -> None:
        from control_plane.production_delivery_monitor import _work_events
        from control_plane.storage.delivery_evidence import DeliveryEvidenceWork
        from control_plane.workflows.production_promotion_backup import (
            require_production_promotion_backup,
            ODOO_PROMOTION_BACKUP_ACTION,
        )
        import click

        self.refuse_original()
        with self.store.delivery_evidence_index() as index:
            events = _work_events(
                self.store,
                self.store.read_product_profile_record(PRODUCT),
                index,
                DeliveryEvidenceWork(
                    key="fixture-direct-promotion",
                    kind="promotion",
                    source_id=self.promotion.record_id,
                    version="fixture-version",
                    baseline=False,
                    processed={},
                ),
                datetime.now(UTC).isoformat(),
            )
        self.assertEqual([event[0] for event in events], [self.promotion.record_id])
        with self.providers():
            with self.assertRaises(click.ClickException):
                require_production_promotion_backup(
                    record_store=self.store,
                    product=PRODUCT,
                    context=CONTEXT,
                    instance="prod",
                    promotion_action=ODOO_PROMOTION_BACKUP_ACTION,
                    backup_record_id=self.original.request.infrastructure_backup_record_id,
                )
        self.assertFalse(
            client_release_odoo_continuation.continuation_left_capture_unused(
                self.store, self.promotion
            )
        )


@unittest.skipUnless(
    os.environ.get("LAUNCHPLANE_TEST_POSTGRES_URL"), "Real PostgreSQL test URL is required"
)
class OdooAcceptedContinuationPostgresTests(OdooAcceptedContinuationTests):
    def database_url(self) -> str:
        from tests.test_postgres_integration import _head_postgres_database

        return self.enterContext(_head_postgres_database())

    def setUp(self, *, queue_promotion: bool = True) -> None:
        from control_plane.contracts.authz_policy_record import (
            LaunchplaneAuthzPolicyRecord,
            authz_policy_sha256,
            build_authz_policy_record_id,
        )

        super().setUp(queue_promotion=queue_promotion)
        policy = LaunchplaneAuthzPolicy()
        digest = authz_policy_sha256(policy)
        self.store.seed_authz_policy_if_absent(
            LaunchplaneAuthzPolicyRecord(
                record_id=build_authz_policy_record_id(revision=1, policy_sha256=digest),
                source="test:odoo-continuation",
                updated_at="2026-09-23T00:00:00Z",
                policy_sha256=digest,
                policy=policy,
            )
        )

    async def test_apply_refuses_busy_instead_of_waiting_on_a_held_lane(self) -> None:
        self.fail_before_result()
        with self.providers():
            body = await self.reviewed_body()
            engine = create_engine(self.store.database_url)
            self.addCleanup(engine.dispose)
            holder = Session(engine)
            self.addCleanup(holder.close)
            PostgresRecordStore._lock_odoo_stable_lane(
                holder, product=PRODUCT, context=CONTEXT, instance="prod"
            )
            responses: list[Response] = []
            with self.assertLogs(level="WARNING") as logs:
                caller = threading.Thread(
                    target=lambda: responses.append(asyncio.run(self.continuation(body))),
                    daemon=True,
                )
                caller.start()
                caller.join(timeout=60)
            holder.rollback()
            caller.join(timeout=60)
        self.assertEqual(len(responses), 1, "the apply waited on the held lane")
        applied = responses[0]
        self.assertEqual(applied.status_code, 409, applied.text)
        self.assertEqual(applied.json()["error"]["code"], "backup_continuation_busy")
        self.assertTrue(any("continuation_lock_timeout" in line for line in logs.output))
        self.assertEqual(
            self.store.read_odoo_prod_promotion_operation_record(self.operation_id), self.failed
        )
