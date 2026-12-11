import unittest
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime, timedelta

import click
from pathlib import Path
from tempfile import TemporaryDirectory
from collections.abc import Callable
from typing import Any, Literal, cast
from unittest.mock import Mock, patch

from control_plane.client_release import (
    advance_client_releases,
    client_release_grant,
    client_release_grant_allows,
    _generic_web_release_authority_allows,
    client_release_step_operation_id,
    client_release_steps,
    ClientReleaseBackoff,
    read_client_release_run,
    release_start_for_acceptance,
)
from control_plane.contracts.product_environment_read_model import build_product_activity_read_model
from control_plane.contracts.promotion_record import (
    ArtifactIdentityReference,
    DeploymentEvidence,
    HealthcheckEvidence,
    PostDeployUpdateEvidence,
    PromotionRecord,
    RollbackExecutionEvidence,
)
from control_plane.contracts.deployment_record import DeploymentRecord
from control_plane.contracts.durable_operation_authorization import (
    DurableOperationAuthorization,
    DurableOperationCallerIdentity,
)
from control_plane.contracts.odoo_prod_promotion_operation import (
    OdooProdPromotionRunResult,
    OdooProdPromotionOperationRecord,
)
from control_plane.contracts.odoo_prod_rollback_operation import (
    OdooProdRollbackResult,
    OdooProdRollbackOperationRecord,
)
from control_plane.contracts.production_backup_authority import ProductionBackupPolicyRecord
from control_plane.contracts.production_backup_gate import ProductionBackupGateWorkerRequest
from control_plane.contracts.verireel_prod_backup_gate import VeriReelProdBackupGateResult
from control_plane.contracts.product_profile_record import ReleaseOnAcceptance
from control_plane.contracts.release_review import (
    ReleaseReviewDecisionRecord,
    ReleaseStart,
)
from control_plane.contracts.artifact_identity import ArtifactAddonSource
from control_plane.contracts.backup_gate_record import BackupGateRecord
from control_plane.contracts.odoo_stable_target_replacement import (
    OdooStableTargetReplacementApplyResult,
)
from control_plane.odoo_release_recovery import (
    odoo_release_recovery_allows,
    odoo_release_recovery_source,
)
from control_plane.workflows.odoo_stable_operation_worker import (
    run_odoo_stable_operation_worker_once,
    OdooStableOperationWorkerResult,
)
from control_plane.workflows.odoo_stable_target_replacement import (
    TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE,
)
from control_plane.dokploy import DokployTargetDefinition
from control_plane.dokploy.api import DokployScheduleExecutionFailed
from control_plane.workflows.odoo_post_deploy import execute_odoo_post_deploy, OdooPostDeployRequest
from control_plane.workflows.production_promotion_backup import ProductionPromotionBackupGuard
from control_plane.workflows.odoo_prod_backup_gate import (
    BACKUP_GATE_SOURCE,
    OdooProdBackupGateResult,
)
from control_plane.contracts.release_tuple_record import ReleaseTupleRecord
from control_plane.contracts.odoo_instance_override_record import OdooInstanceOverrideRecord
from control_plane.contracts.odoo_website_settings import OdooWebsiteSettings
from control_plane.durable_operation_authorization import (
    DurableOperationAuthorizationDeniedError,
    DurableOperationAuthorizationGuard,
)
from control_plane.merge_train_release_hold import (
    MergeTrainReleaseHold,
    MergeTrainReleaseHoldStore,
    merge_train_release_hold,
)
from control_plane.release_review import build_release_review, checklist_digest
from control_plane.storage.postgres import PostgresRecordStore
from control_plane.workflows.odoo_prod_promotion_inputs import OdooProdPromotionInputsResult
from control_plane.contracts.odoo_prod_promotion_operation import OdooProdPromotionRunRequest
from control_plane.workflows.odoo_prod_promotion_run import (
    OdooProdPromotionRunAdmission,
    OdooProdPromotionRunStore,
    admit_odoo_prod_promotion_run,
)
from tests.test_production_backup_provider import _binding
from tests.test_release_review import BASE, HEAD, decision, github_read, profile, seed
from tests.test_odoo_website_settings import intent, profile as website_profile
from tests.test_odoo_post_deploy import _module_update_evidence
from control_plane.odoo_instance_overrides import ODOO_INSTANCE_OVERRIDES_PAYLOAD_ENV_KEY
import base64
import json

PRODUCT = "example-site"
CONTEXT = "example-site"
DRILL_CODE_CHANGED_AT = "control_plane.client_release.ROLLBACK_DRILL_CODE_CHANGED_AT"
StepStatus = Literal["pass", "fail"]


def _deployment(record_id: str, artifact_id: str, *, passed: bool = True) -> DeploymentRecord:
    status: Literal["pass", "fail"] = "pass" if passed else "fail"
    return DeploymentRecord(
        record_id=record_id,
        artifact_identity=ArtifactIdentityReference(artifact_id=artifact_id),
        context=CONTEXT,
        instance="prod",
        source_git_ref=BASE,
        deploy=DeploymentEvidence(
            target_name="example-prod",
            target_type="compose",
            deploy_mode="dokploy-compose-api",
            deployment_id="control-plane-dokploy",
            status="pass",
        ),
        post_deploy_update=PostDeployUpdateEvidence(attempted=True, status=status),
        destination_health=HealthcheckEvidence(status="skipped"),
    )


def _backup_binding(store: object, request: object) -> object:
    """The test binding, moved to the example product's scope."""

    binding = _binding()
    policy = binding.policy.model_dump(mode="json")
    for derived in ("policy_id", "record_id", "policy_digest"):
        policy.pop(derived)
    policy.update(
        product=PRODUCT,
        context=CONTEXT,
        promotion_action=getattr(request, "promotion_action"),
    )
    return ProductionBackupGateWorkerRequest(
        request=request,  # type: ignore[arg-type]
        policy=ProductionBackupPolicyRecord.model_validate(policy),
        source_target=binding.source_target,
        destination_target=binding.destination_target,
    )


class ClientReleaseFixture(unittest.TestCase):
    def database_url(self) -> str:
        return f"sqlite+pysqlite:///{self.root / 'state.sqlite3'}"

    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = PostgresRecordStore(database_url=self.database_url())
        self.addCleanup(self.store.close)
        self.store.ensure_schema()
        seed(self.store)
        self.store.write_deployment_record(_deployment("deployment-prod-1", "artifact-prod"))
        self.review_read = github_read
        for target, replacement in (
            (
                "control_plane.client_release.current_release_review",
                lambda **kwargs: build_release_review(
                    store=cast(Any, self.store),
                    profile=kwargs["profile"],
                    read=self.review_read,
                ),
            ),
            (
                "control_plane.client_release.admit_odoo_prod_promotion_run",
                self._admission,
            ),
            (
                "control_plane.client_release.resolve_odoo_prod_rollback_target",
                lambda **kwargs: None,
            ),
            (
                "control_plane.workflows.production_backup_gate.resolve_production_backup_binding",
                _backup_binding,
            ),
        ):
            replacement_patch = patch(target, side_effect=replacement)
            replacement_patch.start()
            self.addCleanup(replacement_patch.stop)

    def _admission(self, **_kwargs: object) -> OdooProdPromotionRunAdmission:
        testing = self.store.read_release_tuple_record(context_name=CONTEXT, channel_name="testing")
        return OdooProdPromotionRunAdmission(
            inputs_result=OdooProdPromotionInputsResult(
                context=CONTEXT,
                from_instance="testing",
                to_instance="prod",
                request_id="admission",
                input_status="ready",
                artifact_id=testing.artifact_id,
            )
        )

    def switch(self, mode: ReleaseOnAcceptance) -> None:
        current = self.store.read_product_profile_record(PRODUCT)
        self.store.write_product_profile_record(
            current.model_copy(update={"release_on_acceptance": mode})
        )

    def accept(self, *, date: str = "2026-09-23T01:00:00Z") -> ReleaseReviewDecisionRecord:
        accepted = decision(self.store, date=date).model_copy(
            update={
                "release_start": release_start_for_acceptance(
                    store=self.store, profile=self.store.read_product_profile_record(PRODUCT)
                )
            }
        )
        self.store.write_release_review_decision_record(accepted)
        return accepted

    def advance(self) -> tuple[str, ...]:
        return advance_client_releases(store=self.store, control_plane_root=self.root)

    def set_prod(self, artifact_id: str) -> None:
        self.store.write_release_tuple_record(
            ReleaseTupleRecord(
                tuple_id=f"tuple-prod-{artifact_id}",
                context=CONTEXT,
                channel="prod",
                artifact_id=artifact_id,
                repo_shas={"example/site": BASE if artifact_id == "artifact-prod" else HEAD},
                provenance="ship",
                minted_at="2026-09-23T03:00:00Z",
            )
        )

    def finish(self, operation_id: str, status: StepStatus = "pass") -> None:
        finished = {"status": status, "finished_at": "2026-09-23T04:00:00Z"}
        error = {} if status == "pass" else {"error_message": "failed", "error_code": "failed"}
        if operation_id.startswith("production-backup-gate-"):
            backup = self.store.read_verireel_prod_backup_gate_operation_record(operation_id)
            self.store.write_verireel_prod_backup_gate_operation_record(
                backup.model_validate(
                    {
                        **backup.model_dump(mode="json"),
                        **finished,
                        **error,
                        "result": VeriReelProdBackupGateResult(
                            backup_record_id=backup.backup_record_id, backup_status=status
                        ).model_dump(mode="json"),
                    }
                )
            )
            return
        terminal = {
            **finished,
            **error,
            "phase": "completed" if status == "pass" else "failed",
        }
        try:
            promotion = self.store.read_odoo_prod_promotion_operation_record(operation_id)
        except FileNotFoundError:
            rollback = self.store.read_odoo_prod_rollback_operation_record(operation_id)
            self.store.write_odoo_prod_rollback_operation_record(
                rollback.model_validate(
                    {
                        **rollback.model_dump(mode="json"),
                        **terminal,
                        "result": OdooProdRollbackResult(
                            context=CONTEXT,
                            instance="prod",
                            source_channel="previous-deployment",
                            artifact_id=rollback.target.artifact_id,
                            promotion_record_id="promotion-1",
                            rollback_status=status,
                        ).model_dump(mode="json"),
                    }
                )
            )
            return
        self.store.write_odoo_prod_promotion_operation_record(
            promotion.model_validate(
                {
                    **promotion.model_dump(mode="json"),
                    **terminal,
                    "result": OdooProdPromotionRunResult(
                        context=CONTEXT,
                        from_instance="testing",
                        to_instance="prod",
                        request_id=promotion.request.request_id,
                        run_status=status,
                        input_status="ready",
                    ).model_dump(mode="json"),
                }
            )
        )


class ClientReleaseTests(ClientReleaseFixture):
    def test_failures_before_different_steps_are_not_hidden_by_intermediate_delivery(self) -> None:
        from control_plane.production_delivery_monitor import monitor_production_delivery_once

        self.switch("promote_with_rollback_drill")
        accepted = self.accept()
        began = datetime.now(UTC)
        with (
            patch("control_plane.client_release._queue_backup", side_effect=RuntimeError),
            patch(
                "control_plane.production_delivery_monitor.utc_now_timestamp",
                return_value=began.isoformat(),
            ),
            self.assertLogs("control_plane.client_release", level="ERROR"),
        ):
            self.assertEqual(self.advance(), ())
        incident = self.store.list_public_ingress_incident_records(status="open")[0]
        (backup,) = self.advance()
        self.finish(backup)
        (promotion,) = self.advance()
        self.finish(promotion)
        self.set_prod(accepted.checklist.candidate.artifact_id)
        deployed = _deployment("intermediate-delivery", accepted.checklist.candidate.artifact_id)
        deployed.deploy.finished_at = (began + timedelta(seconds=1)).isoformat()
        self.store.write_deployment_record(deployed)
        with (
            patch("control_plane.client_release._queue_rollback", side_effect=RuntimeError),
            patch(
                "control_plane.production_delivery_monitor.utc_now_timestamp",
                return_value=(began + timedelta(seconds=2)).isoformat(),
            ),
            self.assertLogs("control_plane.client_release", level="ERROR"),
        ):
            self.assertEqual(self.advance(), ())
        profile = self.store.read_product_profile_record(PRODUCT)
        self.store.write_product_profile_record(
            profile.model_copy(update={"production_use": "prelaunch"})
        )
        monitor_production_delivery_once(
            self.store,
            observed_at=(began + timedelta(seconds=3)).isoformat(),
        )
        self.assertEqual(
            self.store.read_public_ingress_incident_record(incident.incident_id).status,
            "open",
        )

    def test_failure_before_step_creation_creates_delivery_attention(self) -> None:
        self.switch("promote")
        accepted = self.accept()
        with patch(
            "control_plane.client_release._advance", side_effect=RuntimeError("private-error")
        ):
            with self.assertLogs("control_plane.client_release", level="ERROR"):
                self.assertEqual(self.advance(), ())
        incident = self.store.list_public_ingress_incident_records(status="open")[0]
        self.assertIn(accepted.record_id, incident.summary)
        self.assertNotIn("private-error", incident.summary)

    def test_business_hours_hold_resumes_the_exact_acceptance_and_rechecks_before_promotion(
        self,
    ) -> None:
        from control_plane.contracts.odoo_business_hours import (
            BusinessHoursWindow,
            OdooBusinessHoursPolicy,
        )

        self.switch("promote")
        self.store.write_product_profile_record(
            self.store.read_product_profile_record(PRODUCT).model_copy(
                update={
                    "production_use": "live",
                    "odoo_business_hours": OdooBusinessHoursPolicy(company_id=7),
                }
            )
        )
        accepted = self.accept()
        held = BusinessHoursWindow(
            applies=True,
            blocked_reason="business open",
            next_release_at="2026-10-13T21:00:00Z",
            timezone="America/New_York",
        )
        with patch(
            "control_plane.odoo_business_hours.read_business_hours_window", return_value=held
        ) as window:
            self.assertEqual(self.advance(), ())
            view = read_client_release_run(
                store=self.store,
                profile=self.store.read_product_profile_record(PRODUCT),
                decision=accepted,
                control_plane_root=self.root,
            )
            assert view is not None
            self.assertEqual(view.next_release_at, held.next_release_at)
            self.assertEqual(view.state, "waiting")
            window.return_value = BusinessHoursWindow(applies=True)
            (backup_id,) = self.advance()
            backup = self.store.read_verireel_prod_backup_gate_operation_record(backup_id)
            assert backup.authorization is not None
            self.assertEqual(backup.authorization.release_decision_record_id, accepted.record_id)
            self.finish(backup_id)
            window.return_value = held
            self.assertEqual(self.advance(), ())
            window.return_value = BusinessHoursWindow(applies=True)
            (promotion_id,) = self.advance()
            promotion = self.store.read_odoo_prod_promotion_operation_record(promotion_id)
            self.assertEqual(
                promotion.request.expected_artifact_id, accepted.checklist.candidate.artifact_id
            )
            self.assertEqual(promotion.authorization.release_decision_record_id, accepted.record_id)

    def test_urgent_timing_never_bypasses_acceptance_hold_or_candidate_binding(self) -> None:
        from control_plane.contracts.odoo_business_hours import OdooBusinessHoursPolicy

        self.switch("promote")
        self.store.write_product_profile_record(
            self.store.read_product_profile_record(PRODUCT).model_copy(
                update={
                    "production_use": "live",
                    "odoo_business_hours": OdooBusinessHoursPolicy(company_id=7),
                }
            )
        )
        accepted = self.accept().model_copy(
            update={
                "release_during_business_hours": True,
                "reason": "Staff cannot save orders; urgent fix.",
            }
        )
        self.store.write_release_review_decision_record(accepted)
        with patch("control_plane.odoo_business_hours.read_business_hours_window") as calendar:
            self.switch("held")
            self.assertEqual(self.advance(), ())
            self.switch("promote")
            (backup_id,) = self.advance()
            calendar.assert_not_called()
            self.finish(backup_id)
            testing = self.store.read_release_tuple_record(
                context_name=CONTEXT, channel_name="testing"
            )
            self.store.write_release_tuple_record(
                testing.model_copy(
                    update={"artifact_id": "artifact-prod", "repo_shas": {"example/site": BASE}}
                )
            )
            self.assertEqual(self.advance(), ())

    def test_standing_acceptance_publishes_odoo_candidate_before_gated_drill(self) -> None:
        self.switch("director_standing")
        with patch("control_plane.client_release.publish_release_decision") as publish:
            self.assertEqual(self.advance(), ())
            (accepted,) = self.store.list_release_review_decision_records(product=PRODUCT)
            self.assertEqual(accepted.acceptance_source, "director_standing")
            self.assertEqual(accepted.actor_github_id, profile().owner.github_id)
            self.assertEqual(accepted.checklist.candidate.source_commit, HEAD)
            self.assertEqual(accepted.release_start, "promote_with_rollback_drill")
            publish.assert_called_once()
            self.assertEqual(self.store.list_odoo_prod_promotion_operation_records(), ())
        self.store.write_release_review_decision_record(
            accepted.model_copy(
                update={"release_issue_url": "https://github.com/example/site/issues/1"}
            )
        )
        (backup_id,) = self.advance()
        self.assertEqual(self.advance(), ())
        self.finish(backup_id)
        (promotion_id,) = self.advance()
        promotion = self.store.read_odoo_prod_promotion_operation_record(promotion_id)
        self.assertEqual(
            promotion.request.expected_artifact_id, accepted.checklist.candidate.artifact_id
        )
        self.finish(promotion_id)
        self.set_prod(accepted.checklist.candidate.artifact_id)
        (rollback_id,) = self.advance()
        rollback = self.store.read_odoo_prod_rollback_operation_record(rollback_id)
        self.assertEqual(rollback.target.artifact_id, accepted.checklist.production.artifact_id)
        self.finish(rollback_id)
        self.set_prod(accepted.checklist.production.artifact_id)
        (second_backup_id,) = self.advance()
        self.finish(second_backup_id)
        (repromotion_id,) = self.advance()
        self.finish(repromotion_id)
        self.set_prod(accepted.checklist.candidate.artifact_id)
        self.assertEqual(self.advance(), ())
        current = self.store.read_product_profile_record(PRODUCT)
        run = read_client_release_run(store=self.store, profile=current, decision=accepted)
        assert run is not None
        self.assertEqual(run.state, "passed")
        self.assertEqual(release_start_for_acceptance(store=self.store, profile=current), "promote")

    def test_new_testing_candidate_does_not_supersede_odoo_promotion_or_inverse(self) -> None:
        self.switch("director_standing")
        accepted = self.accept()
        (backup_id,) = self.advance()
        self.finish(backup_id)
        (promotion_id,) = self.advance()
        testing = self.store.read_release_tuple_record(context_name=CONTEXT, channel_name="testing")
        artifact = self.store.read_artifact_manifest(testing.artifact_id)
        newer = artifact.model_copy(update={"artifact_id": "artifact-next"})
        self.store.write_artifact_manifest(newer)
        for promoted in (False, True):
            with self.subTest(promoted=promoted):
                if promoted:
                    self.finish(promotion_id)
                    self.set_prod(accepted.checklist.candidate.artifact_id)
                self.store.write_release_tuple_record(
                    testing.model_copy(
                        update={"tuple_id": "tuple-next", "artifact_id": newer.artifact_id}
                    )
                )
                with patch("control_plane.client_release.publish_release_decision") as publish:
                    self.advance()
                self.assertEqual(
                    self.store.list_release_review_decision_records(product=PRODUCT), (accepted,)
                )
                publish.assert_not_called()
                self.store.write_release_tuple_record(testing)

    def test_failed_odoo_standing_release_keeps_native_failure_without_web_restart(self) -> None:
        self.switch("director_standing")
        accepted = self.accept()
        (backup_id,) = self.advance()
        self.finish(backup_id, "fail")
        with patch(
            "control_plane.client_release.qualified_generic_web_source_inventory"
        ) as web_source:
            self.assertEqual(self.advance(), ())
        web_source.assert_not_called()
        self.assertEqual(
            self.store.list_release_review_decision_records(product=PRODUCT), (accepted,)
        )

    def test_held_product_of_the_standing_client_still_starts_no_release(self) -> None:
        self.switch("held")
        current = self.store.read_product_profile_record(PRODUCT)
        self.store.write_product_profile_record(
            current.model_copy(
                update={
                    "product": "standing-tool",
                    "repository": "example/standing-tool",
                    "release_on_acceptance": "director_standing",
                }
            )
        )
        self.assertEqual(release_start_for_acceptance(store=self.store, profile=current), "")

    def test_settings_release_completes_drill_and_reapplies_accepted_settings(self) -> None:
        self._assert_settings_release_drill(same_artifact=False)

    def test_settings_only_release_completes_drill_and_reapplies_accepted_settings(self) -> None:
        self._assert_settings_release_drill(same_artifact=True)

    def test_prelaunch_release_onto_empty_waits_for_web_database_setup(self) -> None:
        # Catches: CM prelaunch, Dec 10: the data workflow stopped web while its first
        # start was still installing base, so the empty database was never initialized.
        from control_plane.contracts.release_review import AbsentProduction

        self.store.write_product_profile_record(
            website_profile().model_copy(update={"production_use": "prelaunch"})
        )
        self.switch("promote_with_rollback_drill")
        accepted = self.accept()
        onto_empty = accepted.model_copy(
            update={
                "checklist": accepted.checklist.model_copy(
                    update={"production": AbsentProduction.model_construct()}
                )
            }
        )
        waits: list[bool] = []

        def post_deploy(**kwargs: Any) -> dict[str, str]:
            waits.append(kwargs["await_web_setup"])
            return _module_update_evidence(website_indexing_production_use="prelaunch")

        with (
            patch(
                "control_plane.odoo_website_indexing.WebsiteIndexingExecution.observe",
                return_value={
                    "indexing": {"production_use": "prelaunch"},
                    "native": {
                        "website_id": 1,
                        "public_origin": "https://site.example",
                        "production_use": "prelaunch",
                    },
                },
            ),
            patch(
                "control_plane.workflows.odoo_post_deploy._resolve_compose_target_definition",
                return_value=DokployTargetDefinition(
                    context=CONTEXT, instance="prod", public_hosts=("site.example",)
                ),
            ),
            patch(
                "control_plane.workflows.odoo_post_deploy.dokploy_source.read_dokploy_config",
                return_value=("https://provider.example", "test-token"),
            ),
            patch(
                "control_plane.workflows.odoo_post_deploy.dokploy_post_deploy.run_compose_post_deploy_update",
                side_effect=post_deploy,
            ),
        ):
            for decision_record, rollback in (
                (onto_empty, False),
                (accepted, False),
                (onto_empty, True),
            ):
                result = execute_odoo_post_deploy(
                    control_plane_root=self.root,
                    record_store=self.store,
                    request=OdooPostDeployRequest(context=CONTEXT, instance="prod"),
                    artifact_id=accepted.checklist.candidate.artifact_id,
                    release_operation=True,
                    rollback=rollback,
                    release_decision=decision_record,
                )
                self.assertEqual(result.post_deploy_status, "pass")
        self.assertEqual(waits, [True, False, False])

    def _assert_settings_release_drill(self, *, same_artifact: bool) -> None:
        settings = intent()
        if same_artifact:
            settings = settings.model_copy(update={"artifact_id": "artifact-prod"})
            testing = self.store.read_release_tuple_record(
                context_name=CONTEXT, channel_name="testing"
            )
            self.store.write_release_tuple_record(
                testing.model_copy(
                    update={
                        "artifact_id": settings.artifact_id,
                        "repo_shas": {"example/site": BASE},
                    }
                )
            )
            qualified = _deployment("deployment-testing-prod", settings.artifact_id)
            self.store.write_deployment_record(
                qualified.model_copy(
                    update={
                        "instance": "testing",
                        "deploy": qualified.deploy.model_copy(
                            update={"finished_at": "2026-09-23T00:00:00Z"}
                        ),
                    }
                )
            )
        self.store.write_product_profile_record(website_profile())
        self.store.write_odoo_instance_override_record(
            OdooInstanceOverrideRecord(
                context=CONTEXT,
                instance="prod",
                website_settings=settings,
                updated_at="2026-09-23T00:00:00Z",
            )
        )
        self.switch("promote_with_rollback_drill")
        accepted = self.accept()
        applied: list[OdooWebsiteSettings] = []

        def apply_settings(**kwargs: Any) -> dict[str, str]:
            payload = json.loads(
                base64.b64decode(
                    kwargs["workflow_environment_overrides"][
                        ODOO_INSTANCE_OVERRIDES_PAYLOAD_ENV_KEY
                    ]
                )
            )
            settings = OdooWebsiteSettings.model_validate(payload["website_settings"])
            deferred = kwargs["deferred_website_indexing"]
            if deferred is None:
                self.assertEqual(
                    payload["website_indexing"],
                    {
                        "website_id": settings.website_id,
                        "public_origin": settings.public_origin,
                        "production_use": "live",
                    },
                )
            else:
                self.assertIsNone(payload.get("website_indexing"))
                self.assertEqual(deferred["indexing"]["production_use"], "live")
            applied.append(settings)
            return _module_update_evidence(
                website_settings_sha256=settings.digest, website_indexing_production_use="live"
            )

        with (
            patch(
                "control_plane.odoo_website_indexing.WebsiteIndexingExecution.observe",
                return_value={
                    "indexing": {"production_use": "live"},
                    "native": {
                        "website_id": settings.settings.website_id,
                        "public_origin": settings.settings.public_origin,
                        "production_use": "live",
                    },
                },
            ),
            patch(
                "control_plane.workflows.odoo_post_deploy._resolve_compose_target_definition",
                return_value=DokployTargetDefinition(
                    context=CONTEXT, instance="prod", public_hosts=("site.example",)
                ),
            ),
            patch(
                "control_plane.workflows.odoo_post_deploy.dokploy_source.read_dokploy_config",
                return_value=("https://provider.example", "test-token"),
            ),
            patch(
                "control_plane.workflows.odoo_post_deploy.dokploy_post_deploy.run_compose_post_deploy_update",
                side_effect=apply_settings,
            ),
        ):
            for step in client_release_steps(accepted.release_start):
                with self.subTest(step=step.name):
                    queued = self.advance()
                    self.assertTrue(queued, f"{step.name} stalled")
                    (operation_id,) = queued
                    operation = (
                        self.store.read_verireel_prod_backup_gate_operation_record(operation_id)
                        if step.kind == "backup"
                        else self.store.read_odoo_prod_rollback_operation_record(operation_id)
                        if step.kind == "rollback"
                        else self.store.read_odoo_prod_promotion_operation_record(operation_id)
                    )
                    assert operation.authorization is not None
                    self.assertTrue(
                        client_release_grant_allows(self.store, operation.authorization)
                    )
                    if step.kind != "backup":
                        rollback = step.kind == "rollback"
                        version = (
                            accepted.checklist.production
                            if rollback
                            else accepted.checklist.candidate
                        )
                        self.set_prod(version.artifact_id)
                        if rollback and same_artifact:
                            manual = execute_odoo_post_deploy(
                                control_plane_root=self.root,
                                record_store=self.store,
                                request=OdooPostDeployRequest(context=CONTEXT, instance="prod"),
                                artifact_id=version.artifact_id,
                                release_operation=True,
                                rollback=True,
                            )
                            self.assertEqual(manual.post_deploy_status, "pass")
                            self.assertEqual(applied[-1], settings.settings)
                        result = execute_odoo_post_deploy(
                            control_plane_root=self.root,
                            record_store=self.store,
                            request=OdooPostDeployRequest(context=CONTEXT, instance="prod"),
                            artifact_id=version.artifact_id,
                            release_operation=True,
                            restore_release_website_settings=True,
                            rollback=rollback,
                            release_website_settings=accepted.checklist.production_website_settings
                            if rollback
                            else accepted.checklist.website_settings,
                        )
                        self.assertEqual(result.post_deploy_status, "pass")
                        if rollback:
                            self.assertFalse(applied[-1].public_indexing_enabled)
                            self.assertFalse(applied[-1].google_analytics_key)
                            self.assertIsNone(applied[-1].cookies_bar)
                            self.assertIsNone(applied[-1].block_third_party_domains)
                        retained = self.store.read_odoo_instance_override_record(
                            context_name=CONTEXT, instance_name="prod"
                        )
                        self.assertTrue(retained.last_apply.website_settings_verified)
                        assert retained.last_apply.website_settings is not None
                        self.assertEqual(retained.last_apply.website_settings.settings, applied[-1])
                    self.finish(operation_id)

        run = read_client_release_run(
            store=self.store,
            profile=self.store.read_product_profile_record(PRODUCT),
            decision=accepted,
        )
        assert run is not None
        self.assertEqual(run.state, "passed")
        self.assertEqual(applied[0], settings.settings)
        self.assertEqual(applied[-1], settings.settings)
        self.assertEqual(
            self.store.list_release_review_decision_records(product=PRODUCT), (accepted,)
        )

    def test_client_acceptance_promotes_runs_the_drill_and_repromotes_the_same_artifact(
        self,
    ) -> None:
        # A newer passing deployment of another artifact must not become the drill target.
        self.store.write_deployment_record(_deployment("deployment-prod-2", "artifact-other"))
        self.switch("promote_with_rollback_drill")
        accepted = self.accept()
        self.assertEqual(accepted.release_start, "promote_with_rollback_drill")

        (backup_id,) = self.advance()
        self.assertEqual(self.advance(), (), "a queued step is never queued twice")
        backup = self.store.read_verireel_prod_backup_gate_operation_record(backup_id)
        assert backup.authorization is not None
        self.assertEqual(backup.authorization.grant, "client_release_acceptance")
        self.assertEqual(backup.authorization.release_decision_record_id, accepted.record_id)
        self.finish(backup_id)

        (promotion_id,) = self.advance()
        promotion = self.store.read_odoo_prod_promotion_operation_record(promotion_id)
        self.assertEqual(promotion.request.infrastructure_backup_record_id, backup.backup_record_id)
        self.assertEqual(
            promotion.request.expected_artifact_id, accepted.checklist.candidate.artifact_id
        )
        self.finish(promotion_id)
        self.set_prod("artifact-testing")
        self.store.write_deployment_record(_deployment("deployment-prod-3", "artifact-testing"))

        (rollback_id,) = self.advance()
        rollback = self.store.read_odoo_prod_rollback_operation_record(rollback_id)
        self.assertEqual(rollback.target.artifact_id, accepted.checklist.production.artifact_id)
        self.assertEqual(rollback.target.deployment_record_id, "deployment-prod-1")
        self.finish(rollback_id)
        self.set_prod("artifact-prod")

        (second_backup_id,) = self.advance()
        self.assertNotEqual(second_backup_id, backup_id)
        self.finish(second_backup_id)
        (repromotion_id,) = self.advance()
        self.assertNotEqual(repromotion_id, promotion_id)
        self.finish(repromotion_id)
        self.set_prod("artifact-testing")
        self.assertEqual(self.advance(), ())

        profile_record = self.store.read_product_profile_record(PRODUCT)
        run = read_client_release_run(store=self.store, profile=profile_record, decision=accepted)
        assert run is not None
        self.assertEqual(run.state, "passed")
        self.assertEqual(len(run.steps), 5)
        with patch(DRILL_CODE_CHANGED_AT, "2026-09-23T00:59:59Z"):
            self.assertEqual(
                release_start_for_acceptance(store=self.store, profile=profile_record), "promote"
            )
            from control_plane.contracts.release_review import AbsentProduction

            onto_empty = accepted.checklist.model_copy(
                update={"production": AbsentProduction.model_construct()}
            )
            self.assertEqual(
                release_start_for_acceptance(
                    store=self.store, profile=profile_record, checklist=onto_empty
                ),
                "promote_with_rollback_drill",
            )
        with patch(DRILL_CODE_CHANGED_AT, "2026-09-23T01:00:01Z"):
            self.assertEqual(
                release_start_for_acceptance(store=self.store, profile=profile_record),
                "promote_with_rollback_drill",
            )
        self.store.write_release_review_decision_record(
            accepted.model_copy(update={"decided_at": "2026-09-23T01:00:00"})
        )
        with patch(DRILL_CODE_CHANGED_AT, "2026-09-23T00:59:59Z"):
            self.assertEqual(
                release_start_for_acceptance(store=self.store, profile=profile_record),
                "promote_with_rollback_drill",
            )

        # Odoo's generic promotion has no deploy timestamps, and the drill
        # updates its rollback evidence. Each durable promotion still belongs
        # in the timeline at its own completion time.
        for index, operation_id in enumerate((promotion_id, repromotion_id)):
            operation = self.store.read_odoo_prod_promotion_operation_record(operation_id)
            assert operation.result is not None
            finished_at = (
                datetime.fromisoformat(operation.created_at) + timedelta(seconds=index + 1)
            ).isoformat()
            result = operation.result.model_copy(
                update={
                    "promotion_record_id": f"promotion-drill-{index}",
                    "deployment_record_id": f"deployment-drill-{index}",
                    "backup_record_id": f"logical-backup-{index}",
                }
            )
            self.store.write_odoo_prod_promotion_operation_record(
                operation.model_copy(
                    update={"result": result, "finished_at": finished_at, "updated_at": finished_at}
                )
            )
            self.store.write_promotion_record(
                PromotionRecord(
                    record_id=result.promotion_record_id,
                    artifact_identity=ArtifactIdentityReference(artifact_id="artifact-testing"),
                    context=CONTEXT,
                    from_instance="testing",
                    to_instance="prod",
                    deploy=_deployment(result.deployment_record_id, "artifact-testing").deploy,
                    rollback=RollbackExecutionEvidence(
                        attempted=True, status="pass", finished_at=finished_at
                    )
                    if index == 0
                    else RollbackExecutionEvidence(),
                )
            )
        activity = build_product_activity_read_model(record_store=self.store, product=PRODUCT)
        promotions = [event for event in activity.events if event.event_type == "promotion"]
        self.assertEqual(
            {event.records[0].record_id for event in promotions}, {promotion_id, repromotion_id}
        )
        for event in promotions:
            operation = self.store.read_odoo_prod_promotion_operation_record(
                event.records[0].record_id
            )
            assert operation.result is not None
            self.assertEqual(event.status, operation.status)
            self.assertEqual(event.occurred_at, operation.finished_at)
            self.assertEqual(event.context, operation.context)
            self.assertEqual(event.environment, operation.instance)
            self.assertTrue(
                {
                    ("operation", operation.operation_id),
                    ("release_decision", accepted.record_id),
                    ("promotion", operation.result.promotion_record_id),
                    ("deployment", operation.result.deployment_record_id),
                    ("backup_gate", operation.result.backup_record_id),
                    ("backup_gate", operation.request.infrastructure_backup_record_id),
                }
                <= {(link.record_type, link.record_id) for link in event.records}
            )
        self.assertTrue(any(event.event_type == "rollback" for event in activity.events))
        limited = build_product_activity_read_model(
            record_store=self.store, product=PRODUCT, limit=1
        )
        self.assertEqual(limited.events, activity.events[:1])

    def test_nothing_starts_when_held_overridden_or_unsupported(self) -> None:
        self.assertEqual(self.accept().release_start, "")
        self.assertEqual(self.advance(), ())
        self.switch("promote")
        current = self.store.read_product_profile_record(PRODUCT)
        for update in (
            {"driver_id": "unsupported"},
            {"driver_id": "generic-web", "production_use": "prelaunch"},
        ):
            with self.subTest(update=update):
                self.assertEqual(
                    release_start_for_acceptance(
                        store=self.store, profile=current.model_copy(update=update)
                    ),
                    "",
                )
        self.store.write_release_review_decision_record(
            decision(self.store, outcome="overridden", date="2026-09-23T02:00:00Z")
        )
        self.assertEqual(self.advance(), ())

    def test_saved_acceptance_recovers_publication_before_starting_its_release(self) -> None:
        self.switch("promote")
        accepted = self.accept().model_copy(update={"release_issue_url": ""})
        self.store.write_release_review_decision_record(accepted)
        backoff = ClientReleaseBackoff()

        def advance() -> tuple[str, ...]:
            return advance_client_releases(
                store=self.store, control_plane_root=self.root, release_backoff=backoff
            )

        def publish_saved(**kwargs: object) -> str:
            return self.store.record_release_review_decision_publication(
                record_id=accepted.record_id,
                release_issue_url="https://github.com/example/site/issues/99",
            ).release_issue_url

        with (
            patch(
                "control_plane.client_release.publish_release_decision", side_effect=StopIteration
            ) as publish,
            patch("control_plane.client_release.monotonic", return_value=0),
        ):
            with self.assertLogs("control_plane.client_release", level="ERROR"):
                self.assertEqual(advance(), ())
            self.assertEqual(advance(), ())
            publish.assert_called_once()
        with (
            patch("control_plane.client_release.monotonic", return_value=86_400),
            patch(
                "control_plane.client_release.publish_release_decision", side_effect=publish_saved
            ) as publish,
        ):
            (backup,) = advance()
            self.assertTrue(backup.startswith("production-backup-gate-"))
            publish.assert_called_once_with(
                store=self.store,
                control_plane_root=self.root,
                profile=self.store.read_product_profile_record(PRODUCT),
                decision=accepted,
            )
            advance()
            publish.assert_called_once()
        (stored,) = self.store.list_release_review_decision_records(product=PRODUCT)
        self.assertEqual(stored.model_copy(update={"release_issue_url": ""}), accepted)

    def test_publication_recovery_publishes_the_saved_decision_after_testing_moves(self) -> None:
        self.switch("promote")
        accepted = self.accept().model_copy(update={"release_issue_url": ""})
        self.store.write_release_review_decision_record(accepted)
        testing = self.store.read_release_tuple_record(context_name=CONTEXT, channel_name="testing")
        self.store.write_release_tuple_record(
            testing.model_copy(update={"artifact_id": "artifact-prod"})
        )
        with (
            patch(
                "control_plane.client_release.current_release_review",
                side_effect=AssertionError("An accepted release does not reread GitHub"),
            ),
            patch("control_plane.client_release.publish_release_decision") as publish,
            patch("control_plane.client_release._queue_backup"),
        ):
            self.advance()
        publish.assert_called_once()

    def test_publication_recovery_requires_a_complete_saved_checklist(self) -> None:
        self.switch("promote")
        accepted = self.accept()
        item = accepted.checklist.items[0].model_copy(update={"owner_test_notes": ""})
        incomplete = accepted.checklist.model_copy(update={"items": (item,)})
        self.store.write_release_review_decision_record(
            accepted.model_copy(
                update={
                    "checklist": incomplete,
                    "checklist_digest": checklist_digest(incomplete),
                    "release_issue_url": "",
                }
            )
        )
        with (
            patch("control_plane.client_release.publish_release_decision") as publish,
            patch("control_plane.client_release._queue_backup") as enqueue,
        ):
            self.assertEqual(self.advance(), ())
        publish.assert_not_called()
        enqueue.assert_not_called()

    def test_progress_explains_a_hold_and_clears_it_without_starting_work(self) -> None:
        self.switch("promote")
        accepted = self.accept()
        self.switch("held")
        with (
            patch(
                "control_plane.client_release.current_release_review",
                side_effect=AssertionError("Progress reads must not recompile the checklist"),
            ),
            patch("control_plane.client_release.enqueue_production_backup_gate") as enqueue,
        ):
            run = read_client_release_run(
                store=self.store,
                profile=self.store.read_product_profile_record(PRODUCT),
                decision=accepted,
            )
            assert run is not None
            self.assertEqual(run.state, "waiting")
            self.assertIn("hold", run.blocked_reason)
            self.assertTrue(all(step.status == "not_started" for step in run.steps))
            self.switch("promote")
            resumed = read_client_release_run(
                store=self.store,
                profile=self.store.read_product_profile_record(PRODUCT),
                decision=accepted,
            )
            assert resumed is not None
            self.assertEqual(resumed.blocked_reason, "")
            self.assertEqual(resumed.steps, run.steps)
            enqueue.assert_not_called()

    def test_progress_distinguishes_unpublished_and_replaced_decisions(self) -> None:
        self.switch("promote")
        accepted = self.accept()
        unpublished = accepted.model_copy(update={"release_issue_url": ""})
        self.store.write_release_review_decision_record(unpublished)
        run = read_client_release_run(
            store=self.store,
            profile=self.store.read_product_profile_record(PRODUCT),
            decision=unpublished,
        )
        assert run is not None
        self.assertIn("published", run.blocked_reason)
        self.assertEqual(self.advance(), ())
        self.store.write_release_review_decision_record(accepted)
        self.store.write_release_review_decision_record(
            decision(self.store, outcome="changes_requested", date="2026-09-23T02:00:00Z")
        )
        replaced = read_client_release_run(
            store=self.store,
            profile=self.store.read_product_profile_record(PRODUCT),
            decision=accepted,
        )
        assert replaced is not None
        self.assertTrue(replaced.blocked_reason)
        self.assertNotEqual(replaced.blocked_reason, run.blocked_reason)
        self.assertEqual(self.advance(), ())

    def test_progress_explains_changed_lanes_and_preserves_finished_backup(self) -> None:
        self.switch("promote")
        accepted = self.accept()
        (backup_id,) = self.advance()
        self.finish(backup_id)
        ready = read_client_release_run(
            store=self.store,
            profile=self.store.read_product_profile_record(PRODUCT),
            decision=accepted,
        )
        assert ready is not None
        self.assertEqual(ready.blocked_reason, "")
        testing = self.store.read_release_tuple_record(context_name=CONTEXT, channel_name="testing")
        # Use the existing production artifact as a different, fully readable candidate.
        self.store.write_release_tuple_record(
            testing.model_copy(update={"artifact_id": "artifact-prod"})
        )
        with patch(
            "control_plane.client_release.current_release_review",
            side_effect=AssertionError("Known stale lanes need no source-control read"),
        ):
            changed_testing = read_client_release_run(
                store=self.store,
                profile=self.store.read_product_profile_record(PRODUCT),
                decision=accepted,
            )
            assert changed_testing is not None
            self.assertEqual(changed_testing.blocked_reason, "")
            self.assertEqual(changed_testing.steps[0].status, "pass")
            self.assertEqual(changed_testing.steps[0].operation_id, backup_id)
            self.store.write_release_tuple_record(testing)
            self.store.write_odoo_instance_override_record(
                OdooInstanceOverrideRecord(
                    context=CONTEXT,
                    instance="prod",
                    website_settings=intent(),
                    updated_at="2026-09-23T00:00:00Z",
                )
            )
            stale_settings = read_client_release_run(
                store=self.store,
                profile=self.store.read_product_profile_record(PRODUCT),
                decision=accepted,
            )
            assert stale_settings is not None
            self.assertIn("changed after the decision", stale_settings.blocked_reason)
            self.store.write_odoo_instance_override_record(
                OdooInstanceOverrideRecord(
                    context=CONTEXT, instance="prod", updated_at="2026-09-23T00:00:01Z"
                )
            )
            restored = read_client_release_run(
                store=self.store,
                profile=self.store.read_product_profile_record(PRODUCT),
                decision=accepted,
            )
            assert restored is not None
            self.assertEqual(restored.blocked_reason, "")
            self.assertEqual(restored.steps, changed_testing.steps)
            self.set_prod("artifact-testing")
            changed_production = read_client_release_run(
                store=self.store,
                profile=self.store.read_product_profile_record(PRODUCT),
                decision=accepted,
            )
            assert changed_production is not None
            self.assertIn("production", changed_production.blocked_reason)
            self.assertEqual(changed_production.steps, changed_testing.steps)
            self.assertEqual(self.advance(), ())

    def test_terminal_progress_survives_later_holds_and_lane_changes(self) -> None:
        for status in ("pass", "fail"):
            with self.subTest(status=status):
                self.setUp()
                self.switch("promote")
                accepted = self.accept()
                (backup_id,) = self.advance()
                self.finish(backup_id)
                (promotion_id,) = self.advance()
                self.finish(promotion_id, status)
                before = read_client_release_run(
                    store=self.store,
                    profile=self.store.read_product_profile_record(PRODUCT),
                    decision=accepted,
                )
                assert before is not None
                self.assertEqual(before.state, "passed" if status == "pass" else "stopped")
                self.switch("held")
                self.set_prod("artifact-testing")
                after = read_client_release_run(
                    store=self.store,
                    profile=self.store.read_product_profile_record(PRODUCT),
                    decision=accepted,
                )
                self.assertEqual(after, before)

    def test_drill_progress_allows_its_own_production_transition(self) -> None:
        self.switch("promote_with_rollback_drill")
        accepted = self.accept()
        (backup_id,) = self.advance()
        self.finish(backup_id)
        (promotion_id,) = self.advance()
        self.set_prod("artifact-testing")
        for completed in (False, True):
            with self.subTest(completed=completed):
                if completed:
                    self.finish(promotion_id)
                run = read_client_release_run(
                    store=self.store,
                    profile=self.store.read_product_profile_record(PRODUCT),
                    decision=accepted,
                )
                assert run is not None
                self.assertEqual(run.blocked_reason, "")
                self.assertEqual(run.state, "waiting" if completed else "running")

    def test_a_stale_acceptance_starts_nothing(self) -> None:
        self.switch("promote")
        self.accept()
        cases: dict[str, Callable[[], object]] = {
            "a changed production": lambda: self.set_prod("artifact-newer"),
            "a newer decision": lambda: self.store.write_release_review_decision_record(
                decision(self.store, outcome="changes_requested", date="2026-09-23T02:00:00Z")
            ),
            "held releases": lambda: self.switch("held"),
        }
        for label, make_stale in cases.items():
            with self.subTest(label=label):
                self.setUp()
                self.switch("promote")
                self.accept()
                make_stale()
                self.assertEqual(self.advance(), ())

    def test_monitor_indexes_unstarted_release_then_detects_changed_backup_without_history_scan(
        self,
    ) -> None:
        from control_plane.production_delivery_monitor import monitor_production_delivery_once

        self.switch("promote")
        self.accept()
        profile = self.store.read_product_profile_record(PRODUCT)

        def monitor() -> None:
            monitor_production_delivery_once(
                self.store,
                transport_factory=lambda _store, _profile: Mock(
                    get_json=Mock(
                        side_effect=lambda path: (
                            {"sha": HEAD} if "/commits/" in path else {"status": "behind"}
                        )
                    )
                ),
            )

        monitor()
        (backup_id,) = self.advance()
        self.finish(backup_id, "fail")
        with patch.object(
            self.store,
            "list_release_review_decision_records",
            side_effect=AssertionError("Full decision scan"),
        ):
            monitor()
        incidents = self.store.list_public_ingress_incident_records(status="open")
        self.assertEqual(len(incidents), 1)
        from control_plane.client_release import read_client_release_step_views

        accepted = self.store.list_release_review_decision_records(product=profile.product)[0]
        failure = read_client_release_step_views(
            store=self.store, profile=profile, decision=accepted
        )[0].failure
        assert failure is not None
        self.assertIn(failure.code, incidents[0].summary)
        self.assertIn(failure.trace_id or failure.record_id, incidents[0].summary)
        self.assertEqual(profile.product, incidents[0].product)

    def test_a_failed_step_stops_the_release(self) -> None:
        self.switch("promote")
        accepted = self.accept()
        (backup_id,) = self.advance()
        self.finish(backup_id, "fail")
        self.assertEqual(self.advance(), ())
        run = read_client_release_run(
            store=self.store,
            profile=self.store.read_product_profile_record(PRODUCT),
            decision=accepted,
        )
        assert run is not None
        self.assertEqual(run.state, "stopped")

    def test_failed_backup_reason_and_trace_reach_release_and_activity_reads(self) -> None:
        self.switch("promote")
        accepted = self.accept()
        (operation_id,) = self.advance()
        self.finish(operation_id, "fail")
        operation = self.store.read_verireel_prod_backup_gate_operation_record(operation_id)
        self.store.write_verireel_prod_backup_gate_operation_record(
            operation.model_copy(
                update={
                    "error_code": "backup_failed",
                    "error_message": "Backup capture failed. password=do-not-publish https://private.invalid/log",
                }
            )
        )
        profile = self.store.read_product_profile_record(PRODUCT)
        run = read_client_release_run(store=self.store, profile=profile, decision=accepted)
        assert run is not None and run.steps[0].failure is not None
        failure = run.steps[0].failure
        self.assertEqual(failure.code, "backup_failed")
        self.assertIn("Backup capture failed.", failure.reason)
        self.assertEqual(failure.record_id, operation.backup_record_id)
        self.assertEqual(failure.trace_id, operation.runner_trace_id)
        self.assertTrue(failure.trace_id)
        self.assertNotIn("do-not-publish", run.model_dump_json())
        self.assertNotIn("private.invalid", run.model_dump_json())
        activity = build_product_activity_read_model(record_store=self.store, product=PRODUCT)
        event = next(
            event for event in activity.events if event.event_type == "client_release_step"
        )
        self.assertIn(failure.reason, event.summary)
        self.assertIn(failure.code, event.summary)
        ids = {link.record_id for link in event.records}
        self.assertTrue({operation_id, failure.record_id, failure.trace_id} <= ids)
        from control_plane.production_delivery_monitor import monitor_production_delivery_once

        monitor_production_delivery_once(
            self.store,
            transport_factory=lambda _store, _profile: Mock(
                get_json=Mock(return_value={"sha": HEAD})
            ),
        )
        incident = self.store.list_public_ingress_incident_records(status="open")[0]
        self.assertIn(failure.code, incident.summary)
        self.assertIn(failure.trace_id, incident.summary)
        self.assertNotIn("do-not-publish", incident.model_dump_json())
        self.assertNotIn("private.invalid", incident.model_dump_json())
        self.assertEqual(self.advance(), (), "reporting a failure never resumes the release")

    def test_rollback_failure_names_failed_deployment_and_legacy_missing_trace(self) -> None:
        self.switch("promote_with_rollback_drill")
        accepted = self.accept()
        (backup_id,) = self.advance()
        self.finish(backup_id)
        (promotion_id,) = self.advance()
        self.finish(promotion_id)
        self.set_prod("artifact-testing")
        (rollback_id,) = self.advance()
        self.finish(rollback_id, "fail")
        operation = self.store.read_odoo_prod_rollback_operation_record(rollback_id)
        self.assertTrue(operation.runner_trace_id)
        assert operation.result is not None
        reason = "Odoo post-deploy did not prove the requested website company sender was saved."
        self.store.write_odoo_prod_rollback_operation_record(
            operation.model_copy(
                update={
                    "runner_trace_id": "",
                    "error_code": "rollback_fail",
                    "error_message": reason,
                    "result": operation.result.model_copy(
                        update={"deployment_record_id": "failed-deployment"}
                    ),
                }
            )
        )
        run = read_client_release_run(
            store=self.store,
            profile=self.store.read_product_profile_record(PRODUCT),
            decision=accepted,
        )
        assert run is not None and run.steps[2].failure is not None
        self.assertEqual(run.steps[2].failure.reason, reason)
        self.assertEqual(run.steps[2].failure.record_id, "failed-deployment")
        self.assertEqual(run.steps[2].failure.trace_id, "")
        self.assertEqual(run.steps[3].status, "not_started")
        # A failed redeploy that never made a deployment must not name the
        # passing promotion that supplied the rollback target as its failure.
        self.store.write_odoo_prod_rollback_operation_record(
            self.store.read_odoo_prod_rollback_operation_record(rollback_id).model_copy(
                update={
                    "result": operation.result.model_copy(update={"deployment_record_id": ""}),
                }
            )
        )
        run = read_client_release_run(
            store=self.store,
            profile=self.store.read_product_profile_record(PRODUCT),
            decision=accepted,
        )
        assert run is not None and run.steps[2].failure is not None
        self.assertEqual(run.steps[2].failure.record_id, rollback_id)

    def test_failed_promotion_does_not_name_its_passing_backup_as_failure(self) -> None:
        self.switch("promote")
        accepted = self.accept()
        (backup_id,) = self.advance()
        self.finish(backup_id)
        (promotion_id,) = self.advance()
        self.finish(promotion_id, "fail")
        operation = self.store.read_odoo_prod_promotion_operation_record(promotion_id)
        assert operation.result is not None
        self.store.write_odoo_prod_promotion_operation_record(
            operation.model_copy(
                update={
                    "result": operation.result.model_copy(
                        update={
                            "backup_record_id": "passing-backup",
                            "promotion_record_id": "passing-promotion",
                        }
                    ),
                }
            )
        )
        run = read_client_release_run(
            store=self.store,
            profile=self.store.read_product_profile_record(PRODUCT),
            decision=accepted,
        )
        assert run is not None and run.steps[1].failure is not None
        self.assertEqual(run.steps[1].failure.record_id, promotion_id)
        activity = build_product_activity_read_model(record_store=self.store, product=PRODUCT)
        event = next(event for event in activity.events if event.event_type == "promotion")
        self.assertEqual(event.status, operation.status)
        self.assertNotEqual(event.status, "pass")
        self.assertEqual(event.occurred_at, operation.finished_at)

    def test_promotion_activity_tracks_queued_status_and_isolates_products(self) -> None:
        self.switch("promote")
        self.accept()
        (backup_id,) = self.advance()
        self.finish(backup_id)
        (promotion_id,) = self.advance()
        operation = self.store.read_odoo_prod_promotion_operation_record(promotion_id)
        other_profile = self.store.read_product_profile_record(PRODUCT).model_copy(
            update={"product": "other-site"}
        )
        self.store.write_product_profile_record(other_profile)
        activity = build_product_activity_read_model(record_store=self.store, product=PRODUCT)
        event = next(event for event in activity.events if event.event_type == "promotion")
        self.assertEqual(event.status, operation.status)
        self.assertNotEqual(event.status, "pass")
        self.assertEqual(event.occurred_at, operation.updated_at)
        self.assertFalse(
            any(
                event.event_type == "promotion"
                for event in build_product_activity_read_model(
                    record_store=self.store, product=other_profile.product
                ).events
            )
        )

    def test_activity_history_does_not_run_unstarted_release_readiness_checks(self) -> None:
        self.switch("promote_with_rollback_drill")
        accepted = self.accept()
        for index in range(3):
            self.store.write_release_review_decision_record(
                accepted.model_copy(
                    update={
                        "record_id": f"historical-unstarted-release-{index}",
                    }
                )
            )
        with patch(
            "control_plane.client_release.pin_odoo_release_recovery_target",
            side_effect=AssertionError("Activity must not scan recovery candidates"),
        ):
            activity = build_product_activity_read_model(record_store=self.store, product=PRODUCT)
        self.assertFalse(
            any(event.event_type == "client_release_step" for event in activity.events)
        )

    def test_the_worker_recheck_follows_the_decision_client_and_hold(self) -> None:
        self.switch("promote")
        accepted = self.accept()
        grant = client_release_grant(
            decision=accepted,
            action="odoo_prod_promotion_run.execute",
            context=CONTEXT,
            authorized_at="2026-09-23T03:00:00Z",
        )
        self.assertTrue(client_release_grant_allows(self.store, grant))
        self.assertFalse(_generic_web_release_authority_allows(self.store, grant))
        self.assertFalse(
            client_release_grant_allows(
                self.store, grant.model_copy(update={"release_decision_record_id": "other"})
            )
        )
        current = self.store.read_product_profile_record(PRODUCT)
        self.store.write_product_profile_record(
            current.model_copy(
                update={"owner": current.owner.model_copy(update={"github_id": "4242"})}
            )
        )
        self.assertFalse(client_release_grant_allows(self.store, grant))
        self.store.write_product_profile_record(current)
        self.assertTrue(client_release_grant_allows(self.store, grant))
        testing = self.store.read_release_tuple_record(context_name=CONTEXT, channel_name="testing")
        self.store.write_release_tuple_record(
            testing.model_copy(update={"artifact_id": "artifact-b"})
        )
        self.assertTrue(client_release_grant_allows(self.store, grant))
        self.store.write_release_tuple_record(testing)
        self.store.write_odoo_instance_override_record(
            OdooInstanceOverrideRecord(
                context=CONTEXT,
                instance="prod",
                website_settings=intent(),
                updated_at="2026-09-23T00:00:00Z",
            )
        )
        self.assertFalse(client_release_grant_allows(self.store, grant))
        self.store.write_odoo_instance_override_record(
            OdooInstanceOverrideRecord(
                context=CONTEXT, instance="prod", updated_at="2026-09-23T00:00:01Z"
            )
        )
        self.assertTrue(client_release_grant_allows(self.store, grant))
        self.store.write_product_profile_record(
            current.model_copy(update={"repository": current.repository.upper()})
        )
        self.assertTrue(client_release_grant_allows(self.store, grant))
        self.store.write_product_profile_record(
            current.model_copy(update={"repository": "example/other-site"})
        )
        self.assertFalse(client_release_grant_allows(self.store, grant))
        self.store.write_product_profile_record(current)
        self.store.write_product_profile_record(
            current.model_copy(update={"release_on_acceptance": "held"})
        )
        self.assertFalse(client_release_grant_allows(self.store, grant))

        # Only a guard a Client release path builds accepts the grant at all.
        with self.assertRaises(DurableOperationAuthorizationDeniedError) as denied:
            DurableOperationAuthorizationGuard(
                authorization=grant,
                policy_record_reader=lambda: None,  # type: ignore[arg-type,return-value]
            ).authorize_execution()
        self.assertEqual(denied.exception.code, "operation_authorization_client_release_refused")

    def test_the_grant_names_its_decision_and_carries_no_policy_rule(self) -> None:
        self.switch("promote")
        grant = client_release_grant(
            decision=self.accept(),
            action="odoo_prod_promotion_run.execute",
            context=CONTEXT,
            authorized_at="2026-09-23T03:00:00Z",
        )
        payload = grant.model_dump(mode="json")
        for invalid in (
            {"release_decision_record_id": ""},
            {"policy_record_id": "policy-1"},
            {"caller": {**payload["caller"], "role": "admin"}},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                DurableOperationAuthorization.model_validate({**payload, **invalid})
        with self.assertRaises(ValueError):
            DurableOperationAuthorization.model_validate(
                {**payload, "grant": "policy_administrator"}
            )
        with self.assertRaises(ValueError):
            DurableOperationCallerIdentity(identity_type="github_human", login="x", github_id=1)

    def test_queued_promotion_waits_before_provider_effects_and_resumes_without_new_acceptance(
        self,
    ) -> None:
        from control_plane.contracts.odoo_business_hours import (
            BusinessHoursWindow,
            OdooBusinessHoursPolicy,
        )

        accepted, source = self.queued_promotion()
        self.store.write_product_profile_record(
            self.store.read_product_profile_record(PRODUCT).model_copy(
                update={
                    "production_use": "live",
                    "odoo_business_hours": OdooBusinessHoursPolicy(company_id=7),
                }
            )
        )
        with self.promotion_providers(failure="none"):
            with patch(
                "control_plane.odoo_business_hours.read_business_hours_window",
                return_value=BusinessHoursWindow(applies=True, blocked_reason="business open"),
            ):
                with patch(
                    "control_plane.workflows.odoo_prod_promotion_run.execute_odoo_prod_backup_gate"
                ) as effects:
                    self.run_release_worker()
                    effects.assert_not_called()
                waiting = self.store.read_odoo_prod_promotion_operation_record(source.operation_id)
                self.assertEqual(waiting.status, "pending")
                self.assertEqual(waiting.error_code, "business_hours_held")
                self.assertFalse(waiting.lease_owner)
                self.assertEqual(self.store.list_odoo_prod_rollback_operation_records(), ())
            with (
                patch(
                    "control_plane.odoo_business_hours.read_business_hours_window",
                    return_value=BusinessHoursWindow(applies=True),
                ),
                patch(
                    "control_plane.workflows.odoo_stable_operation_worker._utc_now_timestamp",
                    return_value=(
                        datetime.fromisoformat(waiting.updated_at) + timedelta(minutes=5)
                    ).isoformat(),
                ),
            ):
                self.run_release_worker()
            completed = self.store.read_odoo_prod_promotion_operation_record(source.operation_id)
            self.assertEqual(completed.status, "pass", completed.error_message)
            self.assertEqual(completed.authorization.release_decision_record_id, accepted.record_id)

    def test_business_hours_deferral_does_not_starve_another_products_ready_promotion(self) -> None:
        _, source = self.queued_promotion()
        now = datetime.fromisoformat(source.updated_at)
        held = source.model_copy(
            update={"error_code": "business_hours_held", "updated_at": now.isoformat()}
        )
        self.store.write_odoo_prod_promotion_operation_record(held)
        other_product = "another-site"
        other = source.model_copy(
            update={
                "operation_id": source.operation_id + "-another",
                "product": other_product,
                "context": other_product,
                "created_at": (now + timedelta(seconds=1)).isoformat(),
                "request": source.request.model_copy(
                    update={"product": other_product, "context": other_product}
                ),
                "authorization": source.authorization.model_copy(
                    update={"product": other_product, "context": other_product}
                ),
            }
        )
        self.store.write_odoo_prod_promotion_operation_record(other)
        claim_time = now + timedelta(seconds=2)
        selected = self.store.claim_next_odoo_prod_promotion_operation_record(
            lease_owner="other-product-worker",
            claimed_at=claim_time.isoformat(),
            lease_expires_at=(claim_time + timedelta(minutes=1)).isoformat(),
        )
        assert selected is not None
        self.assertEqual(selected.operation_id, other.operation_id)
        self.assertEqual(
            self.store.read_odoo_prod_promotion_operation_record(held.operation_id).status,
            "pending",
        )
        retry_time = now + timedelta(minutes=5)
        resumed = self.store.claim_next_odoo_prod_promotion_operation_record(
            lease_owner="held-product-worker",
            claimed_at=retry_time.isoformat(),
            lease_expires_at=(retry_time + timedelta(minutes=1)).isoformat(),
        )
        assert resumed is not None
        self.assertEqual(resumed.operation_id, held.operation_id)

    def queued_promotion(
        self,
    ) -> tuple[ReleaseReviewDecisionRecord, OdooProdPromotionOperationRecord]:
        self.switch("promote_with_rollback_drill")
        accepted = self.accept()
        (backup_id,) = self.advance()
        self.finish(backup_id)
        (operation_id,) = self.advance()
        return accepted, self.store.read_odoo_prod_promotion_operation_record(operation_id)

    def run_release_worker(self) -> OdooStableOperationWorkerResult:
        result = run_odoo_stable_operation_worker_once(
            record_store=self.store, control_plane_root_path=self.root, lease_owner="release-worker"
        )
        self.assertTrue(result.terminal_write_committed)
        return result

    def test_legacy_in_place_release_finishes_after_its_first_write_without_native_guards(
        self,
    ) -> None:
        from tests.test_odoo_prod_promotion_operation import _ADMINISTRATOR_POLICY, _policy_record

        for authority in ("owner", "director"):
            for checkpoint_after_write in (False, True):
                with self.subTest(authority=authority, effect=checkpoint_after_write):
                    self.setUp()
                    policy = _policy_record(_ADMINISTRATOR_POLICY)
                    revoked_policy = _policy_record(
                        _ADMINISTRATOR_POLICY.model_copy(update={"github_humans": ()}), revision=2
                    )
                    changed = False
                    if authority == "director":
                        self.store.seed_authz_policy_if_absent(policy)
                        self.switch("promote")
                        hotfix = decision(self.store).model_copy(
                            update={
                                "decision": "temporary_hotfix",
                                "actor_github_id": "123",
                                "actor_github_login": "director",
                                "release_start": "promote",
                                "reason": "Repair service.",
                            }
                        )
                        self.store.write_release_review_decision_record(hotfix)
                        (backup_id,) = self.advance()
                        self.finish(backup_id)
                        (operation_id,) = self.advance()
                        source = self.store.read_odoo_prod_promotion_operation_record(operation_id)
                    else:
                        _, source = self.queued_promotion()

                    def change_authority() -> None:
                        nonlocal changed
                        changed = True
                        if authority == "owner":
                            current = self.store.read_product_profile_record(PRODUCT)
                            self.store.write_product_profile_record(
                                current.model_copy(
                                    update={
                                        "owner": current.owner.model_copy(
                                            update={"github_id": "999"}
                                        )
                                    }
                                )
                            )

                    factory = Mock(side_effect=AssertionError("legacy release has no native host"))
                    with (
                        self.promotion_providers(
                            failure="none",
                            after_write=change_authority,
                            checkpoint_after_write=checkpoint_after_write,
                        ),
                        patch(
                            "control_plane.client_release.read_active_authz_policy_record",
                            side_effect=lambda _store: revoked_policy if changed else policy,
                        ),
                        patch(
                            "control_plane.workflows.odoo_stable_operation_worker.read_active_authz_policy_record",
                            side_effect=lambda _store: revoked_policy if changed else policy,
                        ),
                    ):
                        result = run_odoo_stable_operation_worker_once(
                            record_store=self.store,
                            control_plane_root_path=self.root,
                            lease_owner="legacy-worker",
                            cutover_provider_factory=factory,
                        )
                    self.assertTrue(result.terminal_write_committed)
                    self.assertTrue(changed)
                    finished = self.store.read_odoo_prod_promotion_operation_record(
                        source.operation_id
                    )
                    self.assertEqual(finished.status, "pass", finished.error_message)
                    assert finished.result is not None
                    self.assertEqual(
                        self.store.read_promotion_record(
                            finished.result.promotion_record_id
                        ).deploy.status,
                        "pass",
                    )
                    self.assertEqual(
                        self.store.read_environment_inventory(
                            context_name=CONTEXT, instance_name="prod"
                        ).deployment_record_id,
                        finished.result.deployment_record_id,
                    )
                    factory.assert_not_called()

    def test_fresh_drill_rollback_keeps_start_gates_before_its_own_first_write(self) -> None:
        for change in ("hold", "decision"):
            with self.subTest(change=change):
                self.setUp()
                accepted, promotion = self.queued_promotion()
                self.finish(promotion.operation_id)
                self.set_prod(accepted.checklist.candidate.artifact_id)
                self.store.write_deployment_record(
                    _deployment("promoted", accepted.checklist.candidate.artifact_id)
                )
                (rollback_id,) = self.advance()
                if change == "hold":
                    self.switch("held")
                else:
                    self.store.write_release_review_decision_record(
                        decision(
                            self.store, outcome="changes_requested", date="2026-09-23T05:00:00Z"
                        )
                    )
                with patch(
                    "control_plane.workflows.odoo_stable_operation_worker.execute_odoo_prod_rollback"
                ) as effects:
                    self.run_release_worker()
                effects.assert_not_called()
                refused = self.store.read_odoo_prod_rollback_operation_record(rollback_id)
                self.assertEqual(refused.status, "fail")
                self.assertFalse(
                    any(
                        item.evidence.get("production_write_started")
                        for item in refused.checkpoints
                    )
                )
                self.assertEqual(
                    self.store.read_release_tuple_record(
                        context_name=CONTEXT, channel_name="prod"
                    ).artifact_id,
                    accepted.checklist.candidate.artifact_id,
                )

    def test_the_drill_rollback_queues_after_testing_moves_on(self) -> None:
        accepted, promotion = self.queued_promotion()
        self.finish(promotion.operation_id)
        self.set_prod(accepted.checklist.candidate.artifact_id)
        self.store.write_deployment_record(
            _deployment("promoted", accepted.checklist.candidate.artifact_id)
        )
        testing = self.store.read_release_tuple_record(context_name=CONTEXT, channel_name="testing")
        self.store.write_release_tuple_record(
            testing.model_copy(
                update={"artifact_id": "artifact-prod", "repo_shas": {"example/site": BASE}}
            )
        )
        (rollback_id,) = self.advance()
        self.assertEqual(
            self.store.read_odoo_prod_rollback_operation_record(rollback_id).target.artifact_id,
            accepted.checklist.production.artifact_id,
        )

    def test_source_read_outage_does_not_stop_accepted_promotion_or_queue_recovery(self) -> None:
        from control_plane.lane_movement import LaneMovementRefused

        accepted, source = self.queued_promotion()
        with patch(
            "control_plane.workflows.odoo_stable_operation_worker.execute_odoo_prod_promotion_run",
            side_effect=LaneMovementRefused("source_order_unavailable"),
        ) as execute:
            self.run_release_worker()
            for _ in range(3):
                result = run_odoo_stable_operation_worker_once(
                    record_store=self.store,
                    control_plane_root_path=self.root,
                    lease_owner="release-worker",
                )
                self.assertEqual(result.status, "idle")
                operation = self.store.read_odoo_prod_promotion_operation_record(
                    source.operation_id
                )
                self.assertEqual(operation.status, "pending")
                self.assertEqual(operation.error_code, "lane_movement.source_order_unavailable")
                run = read_client_release_run(
                    store=self.store,
                    profile=self.store.read_product_profile_record(PRODUCT),
                    decision=accepted,
                )
                assert run is not None
                self.assertNotEqual(run.state, "stopped")
                self.assertEqual(self.store.list_odoo_prod_rollback_operation_records(), ())
            execute.assert_called_once()

    def test_real_replacement_source_outage_keeps_accepted_release_pending_without_incident(
        self,
    ) -> None:
        from control_plane.lane_movement import LaneMovementRefused
        from control_plane.production_delivery_monitor import monitor_production_delivery_once
        from control_plane.workflows.odoo_stable_target_replacement import (
            execute_odoo_stable_target_replacement_apply,
        )
        from tests.test_odoo_stable_target_replacement import (
            _opw_profile_with_prelaunch_policy,
            _opw_target_record,
            _opw_target_id_record,
            _runtime_environment_records_for_profile,
            _site_environment,
            _request,
        )
        from functools import partial
        from control_plane.contracts.odoo_stable_target_replacement import (
            LAUNCHPLANE_REQUIRED_ODOO_MODULES,
        )

        current = self.store.read_product_profile_record(PRODUCT)
        candidate = self.store.read_artifact_manifest("artifact-testing")
        candidate.odoo_install_modules = LAUNCHPLANE_REQUIRED_ODOO_MODULES
        self.store.write_artifact_manifest(candidate)
        configured = _opw_profile_with_prelaunch_policy(enabled=True)
        current.expected_config = configured.expected_config
        current.runtime_port = configured.runtime_port
        current.health_path = configured.health_path
        current.lanes[1].odoo_data_policy = configured.lanes[0].odoo_data_policy
        self.store.write_product_profile_record(current)
        self.store.write_dokploy_target_record(
            _opw_target_record().model_copy(update={"context": CONTEXT})
        )
        self.store.write_dokploy_target_id_record(
            _opw_target_id_record().model_copy(update={"context": CONTEXT})
        )
        (runtime,) = _runtime_environment_records_for_profile(
            current.model_copy(update={"lanes": (current.lanes[1],)})
        )
        self.store.write_runtime_environment_record(runtime)
        runtime_values = {key: str(value) for key, value in runtime.env.items()}
        accepted, source = self.queued_promotion()
        original_records = self.store.list_deployment_records()
        transport = Mock()
        transport.get_json.return_value = {"sha": HEAD}
        with (
            self.promotion_providers(),
            patch(
                "control_plane.workflows.odoo_prod_promotion.execute_odoo_stable_target_replacement_apply",
                side_effect=partial(
                    execute_odoo_stable_target_replacement_apply, dokploy_request=_request
                ),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_source.read_dokploy_config",
                return_value=("https://provider.example", "test-token"),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.fetch_dokploy_target_payload",
                return_value={
                    "env": "\n".join(f"{key}={value}" for key, value in runtime_values.items()),
                    "appName": "opw-prod-app",
                    "composeFile": "services: {}",
                },
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_api.latest_deployment_for_target",
                return_value={"deploymentId": "old-deploy", "status": "success"},
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(dict(runtime_values)),
            ),
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.require_forward_lane_build",
                side_effect=LaneMovementRefused("source_order_unavailable"),
            ) as source_check,
            patch(
                "control_plane.workflows.odoo_stable_target_replacement.dokploy_compose.sync_dokploy_compose_raw_source"
            ) as dispatch,
        ):
            self.run_release_worker()
            operation = self.store.read_odoo_prod_promotion_operation_record(source.operation_id)
            self.assertEqual(operation.status, "pending", operation.error_message)
            source_check.assert_called_once()
            dispatch.assert_not_called()
        operation = self.store.read_odoo_prod_promotion_operation_record(source.operation_id)
        self.assertEqual(operation.status, "pending", operation.error_message)
        self.assertEqual(
            operation.error_code,
            LaneMovementRefused("source_order_unavailable").record_failure().code,
        )
        self.assertEqual(self.store.list_deployment_records(), original_records)
        assert operation.authorization is not None
        self.assertEqual(operation.authorization.release_decision_record_id, accepted.record_id)
        self.assertEqual(self.store.list_odoo_prod_rollback_operation_records(), ())
        run = read_client_release_run(
            store=self.store,
            profile=self.store.read_product_profile_record(PRODUCT),
            decision=accepted,
        )
        assert run is not None
        self.assertNotEqual(run.state, "stopped")
        monitor_production_delivery_once(
            self.store,
            transport_factory=Mock(return_value=transport),
        )
        self.assertEqual(self.store.list_public_ingress_incident_records(status="open"), ())

    def promotion_providers(
        self,
        *,
        failure: str = "post_deploy",
        after_write: Callable[[], None] | None = None,
        checkpoint_after_write: bool = False,
    ) -> ExitStack:
        # Run the real production workflow and promotion record writes; replace
        # remote backups/deploys with deterministic provider effects.
        stack = ExitStack()
        self.addCleanup(stack.close)
        from tests.support.promotion_backup import stub_verified_promotion_backup

        stub_verified_promotion_backup(self, "control_plane.workflows.odoo_prod_promotion_run")
        stub_verified_promotion_backup(
            self, "control_plane.workflows.odoo_prod_promotion", record=True
        )
        for module in ("odoo_prod_promotion_run", "odoo_prod_promotion"):
            stack.enter_context(patch(f"control_plane.workflows.{module}.require_release_approval"))

        def inputs(**kwargs: Any) -> OdooProdPromotionInputsResult:
            return self._admission(**kwargs).inputs_result.model_copy(
                update={
                    "backup_record_id": "logical-backup",
                    "source_git_ref": HEAD,
                }
            )

        stack.enter_context(
            patch(
                "control_plane.workflows.odoo_prod_promotion_run.resolve_odoo_prod_promotion_inputs",
                side_effect=inputs,
            )
        )

        def backup(**kwargs: Any) -> OdooProdBackupGateResult:
            self.store.write_backup_gate_record(
                BackupGateRecord(
                    record_id="logical-backup",
                    context=CONTEXT,
                    instance="prod",
                    source=BACKUP_GATE_SOURCE,
                    status="pass",
                    created_at="2026-09-23T03:00:00Z",
                    evidence={"snapshot": "verified-logical-backup"},
                )
            )
            return OdooProdBackupGateResult(
                context=CONTEXT,
                instance="prod",
                backup_record_id="logical-backup",
                backup_status="pass",
            )

        stack.enter_context(
            patch(
                "control_plane.workflows.odoo_prod_promotion_run.execute_odoo_prod_backup_gate",
                side_effect=backup,
            )
        )

        def replacement(**kwargs: Any) -> OdooStableTargetReplacementApplyResult:
            checkpoint = kwargs["provider_effect_checkpoint"]
            if failure == "pre_write":
                raise click.ClickException("Preparation refused before any write.")
            checkpoint(TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE)
            if after_write:
                after_write()
            if checkpoint_after_write:
                checkpoint("post_deploy_schedule_trigger")
            if failure == "unknown":
                raise TimeoutError("The deployment response was lost.")
            if failure in {"post_deploy", "post_deploy_timeout"}:

                def remote_command(**provider_kwargs: Any) -> dict[str, str]:
                    provider_kwargs["before_provider_mutation"]("post_deploy_schedule_trigger")
                    raise DokployScheduleExecutionFailed(
                        schedule_id="module-upgrade",
                        deployment_id="failed-upgrade",
                        deployment_status="failed" if failure == "post_deploy" else "running",
                        cause="remote_command_exit"
                        if failure == "post_deploy"
                        else "execution_timeout",
                    )

                with (
                    patch(
                        "control_plane.workflows.odoo_post_deploy._resolve_compose_target_definition",
                        return_value=DokployTargetDefinition(
                            context=CONTEXT,
                            instance="prod",
                            target_type="compose",
                            target_id="example-prod",
                            target_name="example-prod",
                        ),
                    ),
                    patch(
                        "control_plane.workflows.odoo_post_deploy.dokploy_source.read_dokploy_config",
                        return_value=("https://provider.example", "test-token"),
                    ),
                    patch(
                        "control_plane.workflows.odoo_post_deploy.dokploy_post_deploy.run_compose_post_deploy_update",
                        side_effect=remote_command,
                    ),
                ):
                    post_deploy = execute_odoo_post_deploy(
                        control_plane_root=self.root,
                        record_store=self.store,
                        request=OdooPostDeployRequest(
                            context=CONTEXT, instance="prod", phase="deploy"
                        ),
                        provider_effect_checkpoint=checkpoint,
                        hold_uncertain_effects=kwargs["hold_uncertain_effects"],
                    )
                self.assertEqual(post_deploy.post_deploy_status, "fail")
            deployment = _deployment(
                "candidate-deployment", "artifact-testing", passed=failure == "none"
            )
            if failure == "health":
                deployment = deployment.model_copy(
                    update={
                        "post_deploy_update": PostDeployUpdateEvidence(
                            attempted=True, status="pass"
                        ),
                        "destination_health": HealthcheckEvidence(status="fail"),
                    }
                )
            self.store.write_deployment_record(deployment)
            return OdooStableTargetReplacementApplyResult(
                product=PRODUCT,
                context=CONTEXT,
                instance="prod",
                strategy="recreate-in-place",
                artifact_id="artifact-testing",
                deployment_record_id=deployment.record_id,
                deploy_status="pass" if failure == "none" else "fail",
                post_deploy_status=cast(
                    Literal["pass", "fail", "skipped"], deployment.post_deploy_update.status
                ),
                health_status=cast(
                    Literal["pass", "fail", "skipped"], deployment.destination_health.status
                ),
                error_message="" if failure == "none" else "Candidate verification failed.",
            )

        stack.enter_context(
            patch(
                "control_plane.workflows.odoo_prod_promotion.execute_odoo_stable_target_replacement_apply",
                side_effect=replacement,
            )
        )
        return stack

    def test_failed_release_recovers_pinned_baseline_and_never_enters_the_drill(self) -> None:
        for failure in ("post_deploy", "health"):
            with self.subTest(failure=failure):
                self.setUp()
                self.assert_failed_release_recovery(failure)

    def test_failed_settings_release_recovers_its_original_verified_production_settings(
        self,
    ) -> None:
        self.assert_failed_release_recovery("post_deploy", website_settings=True)

    def test_stacked_hotfix_rejection_keeps_the_last_client_accepted_rollback_target(self) -> None:
        self.assert_stacked_hotfix_rejection(begin=True)

    def test_fresh_hotfix_rejection_rollback_refuses_a_later_acceptance(self) -> None:
        self.assert_stacked_hotfix_rejection(begin=False)

    def assert_stacked_hotfix_rejection(self, *, begin: bool) -> None:
        from control_plane.client_release import rejection_rollback_target
        from control_plane.release_review import checklist_digest
        from tests.test_odoo_prod_promotion_operation import _ADMINISTRATOR_POLICY, _policy_record

        self.store.seed_authz_policy_if_absent(_policy_record(_ADMINISTRATOR_POLICY))
        baseline = decision(self.store, date="2026-09-22T00:00:00Z")
        baseline_checklist = baseline.checklist.model_copy(
            update={"candidate": baseline.checklist.production, "database_compatibility": None}
        )
        self.store.write_release_review_decision_record(
            baseline.model_copy(
                update={
                    "checklist": baseline_checklist,
                    "checklist_digest": checklist_digest(baseline_checklist),
                }
            )
        )
        first = decision(self.store).model_copy(
            update={
                "decision": "temporary_hotfix",
                "actor_github_id": "123",
                "actor_github_login": "director",
                "reason": "Restore checkout.",
                "release_start": "promote",
            }
        )
        self.store.write_release_review_decision_record(first)
        self.set_prod(first.checklist.candidate.artifact_id)
        self.store.write_deployment_record(
            _deployment("first-hotfix", first.checklist.candidate.artifact_id)
        )
        newer = self.store.read_artifact_manifest(first.checklist.candidate.artifact_id).model_copy(
            update={"artifact_id": "second-hotfix", "source_commit": "d" * 40}
        )
        self.store.write_artifact_manifest(newer)
        testing = self.store.read_release_tuple_record(context_name=CONTEXT, channel_name="testing")
        self.store.write_release_tuple_record(
            testing.model_copy(update={"artifact_id": newer.artifact_id})
        )
        second = decision(self.store, date="2026-09-23T02:00:00Z").model_copy(
            update={
                "decision": "temporary_hotfix",
                "actor_github_id": first.actor_github_id,
                "actor_github_login": first.actor_github_login,
                "reason": "Repair the remaining checkout error.",
                "release_start": "promote",
            }
        )
        self.store.write_release_review_decision_record(second)
        self.set_prod(second.checklist.candidate.artifact_id)
        self.store.write_deployment_record(_deployment("second-hotfix", newer.artifact_id))
        rejection = second.model_copy(
            update={
                "record_id": "rejected-second-hotfix",
                "decision": "changes_requested",
                "actor_github_id": second.checklist.owner_github_id,
                "actor_github_login": "site-owner",
                "reason": "Checkout still fails.",
                "release_start": "rollback",
                "decided_at": "2026-09-23T03:00:00Z",
            }
        )
        self.store.write_release_review_decision_record(rejection)
        (operation_id,) = self.advance()
        rollback = self.store.read_odoo_prod_rollback_operation_record(operation_id)
        target = rejection_rollback_target(
            self.store, self.store.read_product_profile_record(PRODUCT)
        )
        assert target is not None and target.artifact_identity is not None
        self.assertEqual(rollback.target.artifact_id, target.artifact_identity.artifact_id)
        self.assertEqual(rollback.target.artifact_id, baseline.checklist.production.artifact_id)
        self.assertNotEqual(rollback.target.artifact_id, rejection.checklist.production.artifact_id)
        self.assertTrue(client_release_grant_allows(self.store, rollback.authorization))
        later_acceptance = rejection.model_copy(
            update={
                "record_id": "later-accepted-hotfix",
                "decision": "accepted",
                "release_start": "promote",
                "decided_at": "2026-09-23T04:00:00Z",
            }
        )

        def inverse(**kwargs: Any) -> OdooProdRollbackResult:
            self.assertEqual(kwargs["target"], rollback.target)
            kwargs["provider_effect_checkpoint"](TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE)
            current = self.store.read_odoo_prod_rollback_operation_record(rollback.operation_id)
            self.assertTrue(
                any(item.evidence.get("production_write_started") for item in current.checkpoints)
            )
            self.store.write_release_review_decision_record(later_acceptance)
            self.set_prod(rollback.target.artifact_id)
            kwargs["provider_effect_checkpoint"]("post_deploy_schedule_trigger")
            return OdooProdRollbackResult(
                context=CONTEXT,
                instance="prod",
                source_channel="previous-deployment",
                artifact_id=rollback.target.artifact_id,
                promotion_record_id=rollback.request.promotion_record_id,
                rollback_status="pass",
            )

        if not begin:
            self.store.write_release_review_decision_record(later_acceptance)
        with patch(
            "control_plane.workflows.odoo_stable_operation_worker.execute_odoo_prod_rollback",
            side_effect=inverse,
        ) as effects:
            self.run_release_worker()
        completed = self.store.read_odoo_prod_rollback_operation_record(rollback.operation_id)
        if begin:
            effects.assert_called_once()
            self.assertEqual(completed.status, "pass", completed.error_message)
            self.assertEqual(completed.target, rollback.target)
            self.assertFalse(client_release_grant_allows(self.store, completed.authorization))
        else:
            effects.assert_not_called()
            self.assertEqual(completed.status, "fail")
            self.assertFalse(
                any(item.evidence.get("production_write_started") for item in completed.checkpoints)
            )
            self.assertEqual(
                self.store.read_release_tuple_record(
                    context_name=CONTEXT, channel_name="prod"
                ).artifact_id,
                rejection.checklist.candidate.artifact_id,
            )

    def test_legacy_automatic_inverse_keeps_its_original_binding_after_client_handover(
        self,
    ) -> None:
        _, source = self.queued_promotion()
        with self.promotion_providers():
            self.run_release_worker()
        (recovery,) = self.store.list_odoo_prod_rollback_operation_records()
        profile = self.store.read_product_profile_record(PRODUCT)
        self.store.write_product_profile_record(
            profile.model_copy(
                update={"owner": profile.owner.model_copy(update={"github_id": "999"})}
            )
        )
        self.assertTrue(odoo_release_recovery_allows(self.store, recovery))

        def inverse(**kwargs: Any) -> OdooProdRollbackResult:
            self.assertEqual(kwargs["target"], recovery.target)
            kwargs["provider_effect_checkpoint"](TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE)
            return OdooProdRollbackResult(
                context=CONTEXT,
                instance="prod",
                source_channel="previous-deployment",
                artifact_id=recovery.target.artifact_id,
                promotion_record_id=recovery.request.promotion_record_id,
                rollback_status="pass",
            )

        with patch(
            "control_plane.workflows.odoo_stable_operation_worker.execute_odoo_prod_rollback",
            side_effect=inverse,
        ) as effects:
            self.run_release_worker()
        effects.assert_called_once()
        completed = self.store.read_odoo_prod_rollback_operation_record(recovery.operation_id)
        self.assertEqual(completed.status, "pass", completed.error_message)
        self.assertEqual(completed.authorization, recovery.authorization)
        self.assertEqual(odoo_release_recovery_source(completed), source.operation_id)

    def assert_failed_release_recovery(
        self, failure: str, *, website_settings: bool = False
    ) -> None:
        if website_settings:
            from control_plane.contracts.odoo_instance_override_record import (
                OdooOverrideApplyResult,
            )

            self.store.write_product_profile_record(website_profile())
            original_settings = intent(key="G-PREVIOUS").model_copy(
                update={"artifact_id": "artifact-prod"}
            )
            self.store.write_odoo_instance_override_record(
                OdooInstanceOverrideRecord(
                    context=CONTEXT,
                    instance="prod",
                    website_settings=intent(),
                    last_apply=OdooOverrideApplyResult(
                        attempted=True,
                        status="pass",
                        applied_at="2026-09-23T00:00:00Z",
                        website_settings=original_settings,
                        website_settings_verified=True,
                    ),
                    updated_at="2026-09-23T00:00:00Z",
                )
            )
        accepted, source = self.queued_promotion()
        with self.promotion_providers(failure=failure):
            self.run_release_worker()
        failed = self.store.read_odoo_prod_promotion_operation_record(source.operation_id)
        self.assertEqual(failed.status, "fail")
        assert failed.result is not None
        if website_settings:
            self.assertEqual(accepted.checklist.production_website_settings, original_settings)
            retained = self.store.read_odoo_instance_override_record(
                context_name=CONTEXT, instance_name="prod"
            )
            self.assertFalse(retained.last_apply.website_settings_verified)
        (recovery,) = self.store.list_odoo_prod_rollback_operation_records()
        self.assertEqual(recovery.target.artifact_id, accepted.checklist.production.artifact_id)
        self.assertEqual(recovery.target.deployment_record_id, "deployment-prod-1")
        self.assertEqual(recovery.request.promotion_record_id, failed.result.promotion_record_id)
        self.assertEqual(odoo_release_recovery_source(recovery), source.operation_id)
        if not website_settings:
            self.assertTrue(odoo_release_recovery_allows(self.store, recovery))
        self.assertIsNotNone(merge_train_release_hold(self.store, "example/site"))
        self.store.write_release_review_decision_record(
            decision(self.store, outcome="changes_requested", date="2026-09-23T05:00:00Z")
        )
        self.assertIsNotNone(merge_train_release_hold(self.store, "example/site"))
        self.assertEqual(self.advance(), ())
        self.store.write_deployment_record(
            _deployment("newer-passing-deployment", "artifact-other")
        )

        def recovered(**kwargs: Any) -> OdooStableTargetReplacementApplyResult:
            self.assertEqual(kwargs["request"].artifact_id, recovery.target.artifact_id)
            self.assertEqual(kwargs["request"].data_source_mode, "existing")
            kwargs["provider_effect_checkpoint"](TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE)
            deployment = _deployment(
                "recovered-deployment", recovery.target.artifact_id
            ).model_copy(
                update={
                    "post_deploy_update": PostDeployUpdateEvidence(attempted=True, status="pass"),
                    "destination_health": HealthcheckEvidence(
                        status="pass",
                        verified=True,
                        urls=("https://example.prod/health",),
                        timeout_seconds=30,
                    ),
                }
            )
            self.store.write_deployment_record(deployment)
            self.set_prod(recovery.target.artifact_id)
            if website_settings:
                self.store.update_odoo_instance_override_apply_result(
                    context_name=CONTEXT,
                    instance_name="prod",
                    last_apply=OdooOverrideApplyResult(
                        attempted=True,
                        status="pass",
                        applied_at="2026-09-23T06:00:00Z",
                        website_settings=original_settings,
                        website_settings_verified=True,
                    ),
                    updated_at="2026-09-23T06:00:00Z",
                    source_label="verified-recovery",
                )
            return OdooStableTargetReplacementApplyResult(
                product=PRODUCT,
                context=CONTEXT,
                instance="prod",
                strategy="recreate-in-place",
                artifact_id=recovery.target.artifact_id,
                deployment_record_id=deployment.record_id,
                deploy_status="pass",
                post_deploy_status="pass",
                health_status="pass",
                canonical_status="pass",
                logo_status="pass",
            )

        with patch(
            "control_plane.workflows.odoo_prod_rollback.execute_odoo_stable_target_replacement_apply",
            side_effect=recovered,
        ):
            self.run_release_worker()
        done = self.store.read_odoo_prod_rollback_operation_record(recovery.operation_id)
        self.assertEqual(done.status, "pass")
        assert done.result is not None
        self.assertEqual(done.result.artifact_id, recovery.target.artifact_id)
        self.assertEqual(done.result.rollback_health_status, "pass")
        promotion = self.store.read_promotion_record(recovery.request.promotion_record_id)
        self.assertEqual(promotion.deploy.status, "fail")
        self.assertEqual(promotion.rollback.status, "pass")
        self.assertTrue(promotion.rollback_health.verified)
        self.assertEqual(self.advance(), ())
        run = read_client_release_run(
            store=self.store,
            profile=self.store.read_product_profile_record(PRODUCT),
            decision=accepted,
        )
        assert run is not None
        self.assertEqual(run.state, "stopped")
        self.assertEqual(
            next(step.status for step in run.steps if step.step == "failure-recovery-1"),
            "pass",
        )
        self.assertEqual(
            self.store.read_release_tuple_record(
                context_name=CONTEXT, channel_name="prod"
            ).artifact_id,
            recovery.target.artifact_id,
        )

    def test_pre_write_failure_does_not_queue_recovery_and_unknown_effect_holds_the_lane(
        self,
    ) -> None:
        for failure, status in (
            ("pre_write", "fail"),
            ("unknown", "reconciliation_required"),
            ("post_deploy_timeout", "reconciliation_required"),
        ):
            with self.subTest(failure=failure):
                self.setUp()
                _, source = self.queued_promotion()
                with self.promotion_providers(failure=failure):
                    self.run_release_worker()
                finished = self.store.read_odoo_prod_promotion_operation_record(source.operation_id)
                self.assertEqual(finished.status, status)
                self.assertEqual(self.store.list_odoo_prod_rollback_operation_records(), ())
                self.assertEqual(self.advance(), ())
                if status == "reconciliation_required":
                    self.assertEqual(finished.lease_owner, "")
                    self.assertIsNone(finished.result)
                    persisted, created = (
                        self.store.create_odoo_prod_promotion_operation_record_if_no_active_lane(
                            source.model_copy(
                                update={
                                    "operation_id": "other-operation",
                                    "idempotency_key": "other",
                                }
                            )
                        )
                    )
                    self.assertFalse(created)
                    self.assertEqual(persisted.operation_id, source.operation_id)

    def test_recovery_retains_admitted_authority_after_forward_authority_changes(self) -> None:
        _, source = self.queued_promotion()

        def change_authority() -> None:
            self.switch("held")
            self.store.write_release_review_decision_record(
                decision(self.store, outcome="changes_requested", date="2026-09-23T05:00:00Z")
            )
            testing = self.store.read_release_tuple_record(
                context_name=CONTEXT, channel_name="testing"
            )
            self.store.write_release_tuple_record(
                testing.model_copy(update={"artifact_id": "new-testing"})
            )

        with self.promotion_providers(after_write=change_authority):
            self.run_release_worker()
        (recovery,) = self.store.list_odoo_prod_rollback_operation_records()
        self.assertFalse(client_release_grant_allows(self.store, recovery.authorization))
        self.assertTrue(odoo_release_recovery_allows(self.store, recovery))
        for update in (
            {"target": recovery.target.model_copy(update={"artifact_id": "new-testing"})},
            {
                "authorization": recovery.authorization.model_copy(
                    update={"release_decision_record_id": "another-decision"}
                )
            },
        ):
            self.assertFalse(
                odoo_release_recovery_allows(self.store, recovery.model_copy(update=update))
            )

        def rollback(**kwargs: Any) -> OdooProdRollbackResult:
            kwargs["provider_effect_checkpoint"](TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE)
            return OdooProdRollbackResult(
                context=CONTEXT,
                instance="prod",
                source_channel="previous-deployment",
                artifact_id=recovery.target.artifact_id,
                promotion_record_id=recovery.request.promotion_record_id,
                rollback_status="fail",
                error_message="Recovery verification failed.",
            )

        with patch(
            "control_plane.workflows.odoo_stable_operation_worker.execute_odoo_prod_rollback",
            side_effect=rollback,
        ):
            self.run_release_worker()
        self.assertEqual(
            self.store.read_odoo_prod_rollback_operation_record(recovery.operation_id).status,
            "fail",
        )
        self.assertEqual(
            self.store.read_odoo_prod_promotion_operation_record(source.operation_id).status, "fail"
        )

    def test_recovery_timeout_stays_uncertain_and_is_not_replayed(self) -> None:
        _, source = self.queued_promotion()
        with self.promotion_providers():
            self.run_release_worker()
        (recovery,) = self.store.list_odoo_prod_rollback_operation_records()

        def rollback(**kwargs: Any) -> OdooProdRollbackResult:
            kwargs["provider_effect_checkpoint"](TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE)
            raise TimeoutError("Recovery may still be deploying.")

        with patch(
            "control_plane.workflows.odoo_stable_operation_worker.execute_odoo_prod_rollback",
            side_effect=rollback,
        ):
            self.run_release_worker()
            self.assertEqual(
                run_odoo_stable_operation_worker_once(
                    record_store=self.store,
                    control_plane_root_path=self.root,
                    lease_owner="another-worker",
                ).operation_kind,
                "",
            )
        self.assertEqual(
            self.store.read_odoo_prod_rollback_operation_record(recovery.operation_id).status,
            "reconciliation_required",
        )
        self.assertEqual(
            self.store.read_odoo_prod_promotion_operation_record(source.operation_id).status, "fail"
        )

    def test_claim_and_pre_write_retry_preserve_the_pinned_recovery_binding(self) -> None:
        _, source = self.queued_promotion()
        claimed = self.store.claim_next_odoo_prod_promotion_operation_record(
            lease_owner="worker",
            claimed_at="2026-09-23T05:00:00Z",
            lease_expires_at="2026-09-23T05:01:00Z",
        )
        assert claimed is not None
        self.assertEqual(claimed.checkpoints[0].evidence, source.checkpoints[0].evidence)
        self.store.recover_expired_odoo_prod_promotion_operation_records(
            now="2026-09-23T05:02:00Z",
            safe_phases=("created", "running", "validated"),
            max_attempts=3,
        )
        claimed_again = self.store.claim_next_odoo_prod_promotion_operation_record(
            lease_owner="worker-2",
            claimed_at="2026-09-23T05:03:00Z",
            lease_expires_at="2026-09-23T05:04:00Z",
        )
        assert claimed_again is not None
        self.assertEqual(claimed_again.checkpoints[0].evidence, source.checkpoints[0].evidence)

    def test_failed_promotion_and_recovery_enqueue_commit_atomically(self) -> None:
        _, source = self.queued_promotion()
        original = self.store._release_operation_row

        def reject_recovery(row_type: Any, record: Any) -> Any:
            if isinstance(record, OdooProdRollbackOperationRecord):
                raise RuntimeError("Simulated recovery insert failure.")
            return original(row_type, record)

        with (
            self.promotion_providers(),
            patch.object(self.store, "_release_operation_row", side_effect=reject_recovery),
            self.assertRaisesRegex(RuntimeError, "insert failure"),
        ):
            self.run_release_worker()
        self.assertEqual(
            self.store.read_odoo_prod_promotion_operation_record(source.operation_id).status,
            "running",
        )
        self.assertEqual(self.store.list_odoo_prod_rollback_operation_records(), ())
        persisted, created = (
            self.store.create_odoo_prod_promotion_operation_record_if_no_active_lane(
                source.model_copy(
                    update={"operation_id": "other-operation", "idempotency_key": "other"}
                )
            )
        )
        self.assertFalse(created)
        self.assertEqual(persisted.operation_id, source.operation_id)

    def test_failure_on_repromotion_recovers_the_same_pinned_baseline(self) -> None:
        accepted, first = self.queued_promotion()
        self.finish(first.operation_id)
        self.set_prod(accepted.checklist.candidate.artifact_id)
        (drill_id,) = self.advance()
        self.finish(drill_id)
        self.set_prod(accepted.checklist.production.artifact_id)
        (backup_id,) = self.advance()
        self.finish(backup_id)
        (second_id,) = self.advance()
        with self.promotion_providers():
            self.run_release_worker()
        recoveries = [
            record
            for record in self.store.list_odoo_prod_rollback_operation_records()
            if odoo_release_recovery_source(record)
        ]
        self.assertEqual(len(recoveries), 1)
        self.assertEqual(odoo_release_recovery_source(recoveries[0]), second_id)
        self.assertEqual(
            recoveries[0].target.artifact_id, accepted.checklist.production.artifact_id
        )
        self.assertNotEqual(recoveries[0].operation_id, drill_id)
        self.assertEqual(self.advance(), ())

    def test_backup_guard_refusal_before_first_write_does_not_queue_recovery(self) -> None:
        _, source = self.queued_promotion()

        def backup_guard(**kwargs: Any) -> Any:
            self.store.write_promotion_record(kwargs["pending_promotion"])

            def refused(_phase: str) -> None:
                raise click.ClickException("Backup evidence became stale before the first write.")

            return nullcontext(ProductionPromotionBackupGuard(refused, {}))

        with (
            self.promotion_providers(),
            patch(
                "control_plane.workflows.odoo_prod_promotion.production_promotion_backup_guard",
                side_effect=backup_guard,
            ),
        ):
            self.run_release_worker()
        finished = self.store.read_odoo_prod_promotion_operation_record(source.operation_id)
        self.assertEqual(finished.status, "fail")
        self.assertFalse(
            any(
                checkpoint.evidence.get("production_write_started")
                for checkpoint in finished.checkpoints
            )
        )
        self.assertEqual(self.store.list_odoo_prod_rollback_operation_records(), ())

    def test_missing_passing_baseline_blocks_before_backup_and_explains_the_wait(self) -> None:
        self.store.write_deployment_record(
            _deployment("deployment-prod-1", "artifact-prod", passed=False)
        )
        self.switch("promote")
        accepted = self.accept()
        self.assertEqual(self.advance(), ())
        self.assertEqual(self.store.list_verireel_prod_backup_gate_operation_records(), ())
        run = read_client_release_run(
            store=self.store,
            profile=self.store.read_product_profile_record(PRODUCT),
            decision=accepted,
        )
        assert run is not None
        self.assertEqual(run.state, "waiting")
        self.assertTrue(run.blocked_reason)
        # A release waiting on an admin never holds its merge train.
        self.assertIsNone(merge_train_release_hold(self.store, "example/site"))

    def test_connection_reset_inside_real_rollback_holds_the_recovery_lane(self) -> None:
        _, source = self.queued_promotion()
        with self.promotion_providers():
            self.run_release_worker()
        (recovery,) = self.store.list_odoo_prod_rollback_operation_records()

        def disconnected(**kwargs: Any) -> OdooStableTargetReplacementApplyResult:
            kwargs["provider_effect_checkpoint"](TARGET_REPLACEMENT_FIRST_PROVIDER_WRITE)
            raise ConnectionResetError("Provider accepted the write but disconnected.")

        with patch(
            "control_plane.workflows.odoo_prod_rollback.execute_odoo_stable_target_replacement_apply",
            side_effect=disconnected,
        ):
            self.run_release_worker()
        self.assertEqual(
            self.store.read_odoo_prod_rollback_operation_record(recovery.operation_id).status,
            "reconciliation_required",
        )
        self.assertEqual(
            self.store.read_promotion_record(recovery.request.promotion_record_id).rollback.status,
            "pending",
        )
        self.assertEqual(self.advance(), ())

    def test_an_accepted_release_holds_the_merge_train_of_its_sources_until_it_finishes(
        self,
    ) -> None:
        self.switch("promote")
        self.assertIsNone(merge_train_release_hold(self.store, "example/site"))
        # An unchanged shared source is absent from the checklist but still feeds
        # the candidate, so its train is held too.
        for artifact_id in ("artifact-prod", "artifact-testing"):
            manifest = self.store.read_artifact_manifest(artifact_id)
            self.store.write_artifact_manifest(
                manifest.model_copy(
                    update={
                        "addon_sources": (
                            ArtifactAddonSource(
                                repository="https://github.com/example/shared-addons.git",
                                ref=BASE,
                            ),
                        )
                    }
                )
            )
        accepted = self.accept()
        self.assertEqual(accepted.checklist.shared_sources, ())
        held = MergeTrainReleaseHold(product=PRODUCT)

        self.assertEqual(merge_train_release_hold(self.store, "Example/Site"), held)
        self.assertEqual(merge_train_release_hold(self.store, "example/shared-addons"), held)
        artifact = self.store.read_artifact_manifest(accepted.checklist.candidate.artifact_id)
        repositories = {
            image.source_repository for image in artifact.build_provenance.base_images
        } | {tool.source_repository for tool in artifact.build_provenance.build_tools}
        store = cast(MergeTrainReleaseHoldStore, cast(object, self.store))
        for repository in repositories:
            self.assertEqual(merge_train_release_hold(store, repository), held)
        self.assertIsNone(merge_train_release_hold(self.store, "example/launchplane"))
        (backup_id,) = self.advance()
        self.assertEqual(merge_train_release_hold(self.store, "example/site"), held)
        self.finish(backup_id)
        self.assertEqual(merge_train_release_hold(self.store, "example/site"), held)
        (promotion_id,) = self.advance()
        self.finish(promotion_id)
        self.set_prod("artifact-testing")
        self.assertIsNone(merge_train_release_hold(self.store, "example/site"))

    def test_a_release_that_cannot_run_holds_no_merge_train(self) -> None:
        self.switch("held")
        self.accept()
        self.assertIsNone(merge_train_release_hold(self.store, "example/site"))

        self.switch("promote")
        self.accept(date="2026-09-23T02:00:00Z")
        (backup_id,) = self.advance()
        self.finish(backup_id, "fail")
        self.assertIsNone(merge_train_release_hold(self.store, "example/site"))

        self.accept(date="2026-09-23T03:00:00Z")
        self.assertIsNotNone(merge_train_release_hold(self.store, "example/site"))
        # A hotfix moved production off the reviewed version before any step.
        hotfix = self.store.read_artifact_manifest("artifact-prod")
        self.store.write_artifact_manifest(
            hotfix.model_copy(update={"artifact_id": "artifact-hotfix"})
        )
        self.set_prod("artifact-hotfix")
        self.assertIsNone(merge_train_release_hold(self.store, "example/site"))
        self.set_prod("artifact-prod")
        self.assertIsNotNone(merge_train_release_hold(self.store, "example/site"))
        # An admin promotion between the backup and the promotion step leaves the
        # release unable to promote.
        (backup_id,) = self.advance()
        self.finish(backup_id)
        self.assertIsNotNone(merge_train_release_hold(self.store, "example/site"))
        self.set_prod("artifact-testing")
        self.assertIsNone(merge_train_release_hold(self.store, "example/site"))
        self.set_prod("artifact-prod")
        # An admin holding the product's releases after acceptance stops the start.
        self.switch("held")
        self.assertIsNone(merge_train_release_hold(self.store, "example/site"))
        self.switch("promote")
        self.assertIsNotNone(merge_train_release_hold(self.store, "example/site"))
        # Testing moved off the accepted candidate, so this release can never start.
        self.store.write_release_tuple_record(
            ReleaseTupleRecord(
                tuple_id="tuple-testing-moved",
                context=CONTEXT,
                channel="testing",
                artifact_id="artifact-prod",
                repo_shas={"example/site": BASE},
                provenance="ship",
                minted_at="2026-09-23T04:00:00Z",
            )
        )
        self.assertIsNone(merge_train_release_hold(self.store, "example/site"))


class AcceptedArtifactAdmissionTests(unittest.TestCase):
    def test_a_run_for_an_accepted_artifact_blocks_when_testing_moved(self) -> None:
        inputs = OdooProdPromotionInputsResult(
            context=CONTEXT,
            from_instance="testing",
            to_instance="prod",
            request_id="release",
            input_status="ready",
            artifact_id="artifact-b",
        )
        with (
            patch(
                "control_plane.workflows.odoo_prod_promotion_run.resolve_odoo_prod_promotion_inputs",
                return_value=inputs,
            ),
            patch(
                "control_plane.workflows.odoo_prod_promotion_run.require_release_approval"
            ) as approval,
        ):
            admission = admit_odoo_prod_promotion_run(
                control_plane_root=Path("."),
                record_store=cast(OdooProdPromotionRunStore, object()),
                request=OdooProdPromotionRunRequest(
                    context=CONTEXT,
                    product=PRODUCT,
                    request_id="release",
                    expected_artifact_id="artifact-a",
                ),
            )
        self.assertIn("new decision", admission.blocked_reason)
        approval.assert_not_called()


class ReleaseStepTests(unittest.TestCase):
    def test_step_operation_ids_differ_per_decision_and_step(self) -> None:
        start: ReleaseStart = "promote_with_rollback_drill"
        steps = client_release_steps(start)
        accepted = ReleaseReviewDecisionRecord.model_construct(record_id="decision-a")
        other = ReleaseReviewDecisionRecord.model_construct(record_id="decision-b")
        ids = {
            client_release_step_operation_id(profile=profile(), decision=record, step=step)
            for record in (accepted, other)
            for step in steps
        }
        self.assertEqual(len(ids), 2 * len(steps))


if __name__ == "__main__":
    unittest.main()
