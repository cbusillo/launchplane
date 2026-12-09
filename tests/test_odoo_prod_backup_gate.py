import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import click
from pydantic import ValidationError

from control_plane.contracts.backup_gate_record import BackupGateRecord
from control_plane.contracts.dokploy_target_id_record import DokployTargetIdRecord
from control_plane.contracts.dokploy_target_record import DokployTargetRecord
from control_plane.workflows.odoo_prod_backup_gate import (
    RETAINED_VOLUME_BACKUP_IMPORT_SOURCE,
    OdooProdBackupGateRequest,
    OdooProdBackupVerificationRequest,
    execute_odoo_prod_backup_gate,
    execute_odoo_prod_backup_verification,
)
from control_plane import runtime_platform_credentials
from control_plane.runtime_environments import SiteRuntimeEnvironment
from control_plane.workflows.odoo_prod_backup_gate import (
    _runtime_values as resolve_backup_runtime_values,
)


def _site_environment(values: dict[str, str]) -> SiteRuntimeEnvironment:
    return SiteRuntimeEnvironment(values=values, secret_keys=frozenset())


def _target_record() -> DokployTargetRecord:
    return DokployTargetRecord(
        context="cm",
        instance="prod",
        target_type="compose",
        target_name="cm-prod",
        deploy_timeout_seconds=900,
        healthcheck_path="/web/health",
        healthcheck_timeout_seconds=180,
        domains=("cm-prod.shinycomputers.com",),
        env={},
        updated_at="2026-04-27T00:00:00Z",
    )


def _target_id_record() -> DokployTargetIdRecord:
    return DokployTargetIdRecord(
        context="cm",
        instance="prod",
        target_id="cm-prod-compose-id",
        updated_at="2026-04-27T00:00:00Z",
    )


def _runtime_values() -> dict[str, str]:
    return {
        "ODOO_DB_NAME": "cm",
        "ODOO_FILESTORE_PATH": "/volumes/data/filestore",
        "ODOO_BACKUP_ROOT": "/volumes/data/backups/launchplane",
    }


def _backup_evidence() -> dict[str, str]:
    backup_dir = "/volumes/data/backups/launchplane/cm/backup-gate-cm-prod-1"
    return {
        "database_name": "cm",
        "filestore_path": "/volumes/data/filestore",
        "backup_root": "/volumes/data/backups/launchplane",
        "backup_dir": backup_dir,
        "database_dump_path": f"{backup_dir}/cm.dump",
        "filestore_archive_path": f"{backup_dir}/cm-filestore.tar.gz",
        "manifest_path": f"{backup_dir}/manifest.json",
    }


def _passing_backup_record() -> BackupGateRecord:
    return BackupGateRecord(
        record_id="backup-gate-cm-prod-1",
        context="cm",
        instance="prod",
        created_at="2026-07-25T00:00:00Z",
        source="launchplane-odoo-prod-backup-gate",
        required=True,
        status="pass",
        evidence=_backup_evidence(),
    )


def _passing_verification_evidence() -> dict[str, object]:
    return {
        "schema_version": 1,
        "verification_nonce": "c" * 64,
        "backup_record_id": "backup-gate-cm-prod-1",
        "database_name": "cm",
        "verification_status": "pass",
        "manifest_status": "pass",
        "sha256_status": "pass",
        "pg_restore_status": "pass",
        "tar_status": "pass",
        "staging_space_status": "pass",
        "database_dump_sha256": "a" * 64,
        "filestore_archive_sha256": "e" * 64,
        "database_dump_size": 4096,
        "filestore_archive_size": 8192,
        "pg_restore_entry_count": 42,
        "filestore_member_count": 128,
        "filestore_unpacked_size": 16384,
        "data_volume_free_bytes": 32768,
        "staging_required_bytes": 16384,
        "failure_code": "",
    }


def _passing_backup_capture_evidence() -> dict[str, object]:
    return {
        "schema_version": 3,
        "backup_nonce": "c" * 64,
        "backup_record_id": "backup-gate-cm-prod-1",
        "database_name": "cm",
        "database_dump_sha256": "a" * 64,
        "filestore_archive_sha256": "e" * 64,
        "database_dump_size": 4096,
        "filestore_archive_size": 8192,
        "consistency_protocol": "postgres-exported-snapshot-odoo-hardlinks-v1",
        "postgres_snapshot_id": "00000001-00000001-1",
        "recovery_point_at": "2026-10-09T00:00:00+00:00",
        "image_id": "sha256:" + "d" * 64,
        "attachment_count": 2,
        "attachment_file_count": 1,
        "attachment_inventory_sha256": "e" * 64,
    }


class OdooProdBackupGateWorkflowTests(unittest.TestCase):
    def test_backup_gate_request_accepts_profile_owned_context(self) -> None:
        request = OdooProdBackupGateRequest(
            context=" New-Site ",
            backup_record_id="backup-gate-new-site-prod-1",
        )

        self.assertEqual(request.context, "new-site")

    def test_backup_gate_request_rejects_blank_context(self) -> None:
        with self.assertRaisesRegex(ValidationError, "requires context"):
            OdooProdBackupGateRequest(
                context=" ",
                backup_record_id="backup-gate-new-site-prod-1",
            )

    def _record_store(self) -> Mock:
        record_store = Mock()
        record_store.read_dokploy_target_record.return_value = _target_record()
        record_store.read_dokploy_target_id_record.return_value = _target_id_record()
        return record_store

    def test_backup_checkpoint_denial_preserves_authorization_reason(self) -> None:
        from control_plane.durable_operation_authorization import (
            DurableOperationAuthorizationDeniedError,
        )

        refusal = DurableOperationAuthorizationDeniedError(
            code="operation_authorization_revoked", message="fixture denial"
        )
        store = self._record_store()

        def checkpoint(_phase: str) -> None:
            raise refusal

        def provider(**kwargs: object) -> dict[str, object]:
            callback = kwargs["before_provider_mutation"]
            assert callable(callback)
            callback("backup_schedule_upsert")
            self.fail("The denied backup effect must not start")

        with (
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_source.read_dokploy_config",
                return_value=("fixture", "fixture"),
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_post_deploy.run_compose_odoo_backup_gate",
                side_effect=provider,
            ),
        ):
            with self.assertRaises(DurableOperationAuthorizationDeniedError) as caught:
                execute_odoo_prod_backup_gate(
                    control_plane_root=Path("."),
                    record_store=store,
                    request=OdooProdBackupGateRequest(
                        context="cm", backup_record_id="backup-denied"
                    ),
                    runtime_values=_runtime_values(),
                    provider_effect_checkpoint=checkpoint,
                )
        self.assertIs(caught.exception, refusal)
        self.assertEqual(store.write_backup_gate_record.call_args.args[0].status, "fail")

    def test_backup_gate_captures_backup_and_writes_pass_record(self) -> None:
        record_store = self._record_store()

        with (
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_source.read_dokploy_config",
                return_value=("https://dokploy.example", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_post_deploy.run_compose_odoo_backup_gate",
                return_value=_passing_backup_capture_evidence(),
            ) as run_backup_mock,
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.python_secrets.token_hex",
                return_value="c" * 64,
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(_runtime_values()),
            ),
        ):
            result = execute_odoo_prod_backup_gate(
                control_plane_root=Path("/control-plane"),
                record_store=record_store,
                request=OdooProdBackupGateRequest(
                    context="cm",
                    backup_record_id="backup-gate-cm-prod-1",
                ),
            )

        self.assertEqual(result.backup_status, "pass")
        self.assertEqual(result.backup_record_id, "backup-gate-cm-prod-1")
        self.assertEqual(
            result.database_dump_path,
            "/volumes/data/backups/launchplane/cm/backup-gate-cm-prod-1/cm.dump",
        )
        run_backup_mock.assert_called_once()
        self.assertEqual(run_backup_mock.call_args.kwargs["database_name"], "cm")
        self.assertEqual(run_backup_mock.call_args.kwargs["backup_nonce"], "c" * 64)
        self.assertEqual(
            run_backup_mock.call_args.kwargs["filestore_path"],
            "/volumes/data/filestore",
        )
        self.assertEqual(
            run_backup_mock.call_args.kwargs["backup_root"],
            "/volumes/data/backups/launchplane",
        )
        self.assertEqual(record_store.write_backup_gate_record.call_count, 2)
        pending_record = record_store.write_backup_gate_record.call_args_list[0].args[0]
        final_record = record_store.write_backup_gate_record.call_args_list[-1].args[0]
        self.assertIsInstance(final_record, BackupGateRecord)
        self.assertEqual(pending_record.status, "pending")
        self.assertEqual(final_record.status, "pass")
        self.assertEqual(final_record.source, "launchplane-odoo-prod-backup-gate")
        self.assertEqual(
            final_record.evidence["filestore_archive_path"],
            "/volumes/data/backups/launchplane/cm/backup-gate-cm-prod-1/cm-filestore",
        )
        self.assertEqual(final_record.evidence["backup_nonce"], "c" * 64)
        self.assertEqual(final_record.evidence["database_dump_sha256"], "a" * 64)
        self.assertEqual(final_record.evidence["database_dump_size"], "4096")

    def test_backup_gate_never_reuses_a_passing_backup_record(self) -> None:
        record_store = self._record_store()
        passing = BackupGateRecord(
            record_id="backup-gate-cm-prod-1",
            context="cm",
            instance="prod",
            created_at="2026-12-08T23:34:32Z",
            source="launchplane-odoo-prod-backup-gate",
            required=True,
            status="pass",
            evidence={"backup_dir": "/volumes/data/backups/launchplane/cm/backup-gate-cm-prod-1"},
        )
        record_store.read_backup_gate_record.return_value = passing

        with (
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_post_deploy.run_compose_odoo_backup_gate",
            ) as run_backup_mock,
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(_runtime_values()),
            ),
        ):
            result = execute_odoo_prod_backup_gate(
                control_plane_root=Path("/control-plane"),
                record_store=record_store,
                request=OdooProdBackupGateRequest(
                    context="cm",
                    backup_record_id="backup-gate-cm-prod-1",
                ),
            )

        self.assertEqual(result.backup_status, "fail")
        run_backup_mock.assert_not_called()
        record_store.write_backup_gate_record.assert_not_called()

    def test_backup_gate_rejects_provider_result_for_different_request(self) -> None:
        record_store = self._record_store()
        provider_evidence = _passing_backup_capture_evidence()
        provider_evidence["backup_nonce"] = "d" * 64

        with (
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_source.read_dokploy_config",
                return_value=("https://dokploy.example", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_post_deploy.run_compose_odoo_backup_gate",
                return_value=provider_evidence,
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.python_secrets.token_hex",
                return_value="c" * 64,
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(_runtime_values()),
            ),
        ):
            result = execute_odoo_prod_backup_gate(
                control_plane_root=Path("/control-plane"),
                record_store=record_store,
                request=OdooProdBackupGateRequest(
                    context="cm",
                    backup_record_id="backup-gate-cm-prod-1",
                ),
            )

        self.assertEqual(result.backup_status, "fail")
        final_record = record_store.write_backup_gate_record.call_args_list[-1].args[0]
        self.assertEqual(final_record.status, "fail")
        self.assertIn("did not match the exact request", final_record.evidence["error_message"])

    def test_failed_backup_gate_writes_fail_record_without_evidence(self) -> None:
        record_store = self._record_store()

        with (
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_source.read_dokploy_config",
                return_value=("https://dokploy.example", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_post_deploy.run_compose_odoo_backup_gate",
                side_effect=click.ClickException("backup failed"),
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(_runtime_values()),
            ),
        ):
            result = execute_odoo_prod_backup_gate(
                control_plane_root=Path("/control-plane"),
                record_store=record_store,
                request=OdooProdBackupGateRequest(
                    context="cm",
                    backup_record_id="backup-gate-cm-prod-1",
                ),
            )

        self.assertEqual(result.backup_status, "fail")
        self.assertIn("backup failed", result.error_message)
        final_record = record_store.write_backup_gate_record.call_args_list[-1].args[0]
        self.assertEqual(final_record.status, "fail")
        self.assertEqual(final_record.evidence["error_message"], "backup failed")
        self.assertEqual(
            final_record.evidence["database_dump_path"],
            "/volumes/data/backups/launchplane/cm/backup-gate-cm-prod-1/cm.dump",
        )

    def test_backup_gate_requires_database_name_in_runtime_environment_records(self) -> None:
        record_store = self._record_store()

        with (
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment({}),
            ),
            self.assertRaises(click.ClickException),
        ):
            execute_odoo_prod_backup_gate(
                control_plane_root=Path("/control-plane"),
                record_store=record_store,
                request=OdooProdBackupGateRequest(
                    context="cm",
                    backup_record_id="backup-gate-cm-prod-1",
                ),
            )

        record_store.write_backup_gate_record.assert_not_called()

    def test_backup_gate_requires_backup_root_in_runtime_environment_records(self) -> None:
        record_store = self._record_store()
        runtime_values = _runtime_values()
        runtime_values.pop("ODOO_BACKUP_ROOT")

        with (
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(runtime_values),
            ),
            self.assertRaises(click.ClickException),
        ):
            execute_odoo_prod_backup_gate(
                control_plane_root=Path("/control-plane"),
                record_store=record_store,
                request=OdooProdBackupGateRequest(
                    context="cm",
                    backup_record_id="backup-gate-cm-prod-1",
                ),
            )

        record_store.write_backup_gate_record.assert_not_called()

    def test_backup_gate_rejects_backup_root_outside_dedicated_launchplane_path(self) -> None:
        record_store = self._record_store()
        runtime_values = _runtime_values()
        runtime_values["ODOO_BACKUP_ROOT"] = "/volumes/data"

        with (
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(runtime_values),
            ),
            self.assertRaisesRegex(click.ClickException, "dedicated Launchplane backup root"),
        ):
            execute_odoo_prod_backup_gate(
                control_plane_root=Path("/control-plane"),
                record_store=record_store,
                request=OdooProdBackupGateRequest(
                    context="cm",
                    backup_record_id="backup-gate-cm-prod-1",
                ),
            )

        record_store.write_backup_gate_record.assert_not_called()

    def test_backup_verification_reads_exact_gate_and_returns_redacted_evidence(self) -> None:
        record_store = self._record_store()
        record_store.read_backup_gate_record.return_value = _passing_backup_record()

        with (
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_source.read_dokploy_config",
                return_value=("https://dokploy.example", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_post_deploy.run_compose_odoo_backup_verification",
                return_value=_passing_verification_evidence(),
            ) as run_verification_mock,
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.python_secrets.token_hex",
                return_value="c" * 64,
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(_runtime_values()),
            ),
        ):
            result = execute_odoo_prod_backup_verification(
                control_plane_root=Path("/control-plane"),
                record_store=record_store,
                request=OdooProdBackupVerificationRequest(
                    context="cm",
                    backup_record_id="backup-gate-cm-prod-1",
                ),
            )

        self.assertEqual(result.verification_status, "pass")
        self.assertEqual(result.database_dump_sha256, "a" * 64)
        self.assertEqual(result.pg_restore_entry_count, 42)
        self.assertTrue(result.verification_record_id.startswith("odoo-backup-verification-"))
        self.assertNotIn("backup_root", result.model_dump())
        self.assertNotIn("database_dump_path", result.model_dump())
        record_store.read_backup_gate_record.assert_called_once_with("backup-gate-cm-prod-1")
        self.assertEqual(
            run_verification_mock.call_args.kwargs["manifest_path"],
            "/volumes/data/backups/launchplane/cm/backup-gate-cm-prod-1/manifest.json",
        )
        self.assertEqual(run_verification_mock.call_args.kwargs["verification_nonce"], "c" * 64)
        verification_record = record_store.write_backup_gate_record.call_args.args[0]
        self.assertEqual(verification_record.record_id, result.verification_record_id)
        self.assertEqual(verification_record.status, "pass")
        self.assertEqual(verification_record.evidence["backup_record_id"], result.backup_record_id)
        self.assertEqual(verification_record.evidence["verification_nonce"], "c" * 64)
        self.assertEqual(
            verification_record.evidence["database_dump_sha256"],
            "a" * 64,
        )

    def test_backup_verification_accepts_retained_volume_import_source(self) -> None:
        record_store = self._record_store()
        record_store.read_backup_gate_record.return_value = _passing_backup_record().model_copy(
            update={"source": RETAINED_VOLUME_BACKUP_IMPORT_SOURCE}
        )

        with (
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_source.read_dokploy_config",
                return_value=("https://dokploy.example", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_post_deploy.run_compose_odoo_backup_verification",
                return_value=_passing_verification_evidence(),
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.python_secrets.token_hex",
                return_value="c" * 64,
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(_runtime_values()),
            ),
        ):
            result = execute_odoo_prod_backup_verification(
                control_plane_root=Path("/control-plane"),
                record_store=record_store,
                request=OdooProdBackupVerificationRequest(
                    context="cm",
                    backup_record_id="backup-gate-cm-prod-1",
                ),
            )

        self.assertEqual(result.verification_status, "pass")

    def test_backup_verification_rejects_provider_result_for_different_request(self) -> None:
        record_store = self._record_store()
        record_store.read_backup_gate_record.return_value = _passing_backup_record()
        mismatched_evidence = _passing_verification_evidence()
        mismatched_evidence["verification_nonce"] = "d" * 64

        with (
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_source.read_dokploy_config",
                return_value=("https://dokploy.example", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_post_deploy.run_compose_odoo_backup_verification",
                return_value=mismatched_evidence,
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.python_secrets.token_hex",
                return_value="c" * 64,
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(_runtime_values()),
            ),
        ):
            result = execute_odoo_prod_backup_verification(
                control_plane_root=Path("/control-plane"),
                record_store=record_store,
                request=OdooProdBackupVerificationRequest(
                    context="cm",
                    backup_record_id="backup-gate-cm-prod-1",
                ),
            )

        self.assertEqual(result.verification_status, "fail")
        self.assertEqual(result.failure_code, "provider_verification_failed")
        verification_record = record_store.write_backup_gate_record.call_args.args[0]
        self.assertEqual(verification_record.status, "fail")
        self.assertEqual(
            verification_record.evidence["failure_code"],
            "provider_verification_failed",
        )

    def test_backup_verification_rejects_path_authority_drift_before_provider_read(self) -> None:
        record_store = self._record_store()
        record_store.read_backup_gate_record.return_value = _passing_backup_record().model_copy(
            update={"evidence": {**_backup_evidence(), "manifest_path": "/unexpected/path"}}
        )

        with (
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(_runtime_values()),
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_post_deploy.run_compose_odoo_backup_verification"
            ) as run_verification_mock,
            self.assertRaisesRegex(click.ClickException, "path authority"),
        ):
            execute_odoo_prod_backup_verification(
                control_plane_root=Path("/control-plane"),
                record_store=record_store,
                request=OdooProdBackupVerificationRequest(
                    context="cm",
                    backup_record_id="backup-gate-cm-prod-1",
                ),
            )

        run_verification_mock.assert_not_called()

    def test_backup_verification_rejects_non_passing_backup_record(self) -> None:
        record_store = self._record_store()
        record_store.read_backup_gate_record.return_value = _passing_backup_record().model_copy(
            update={"status": "fail"}
        )

        with (
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(_runtime_values()),
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_post_deploy.run_compose_odoo_backup_verification"
            ) as run_verification_mock,
            self.assertRaisesRegex(click.ClickException, "exact passing"),
        ):
            execute_odoo_prod_backup_verification(
                control_plane_root=Path("/control-plane"),
                record_store=record_store,
                request=OdooProdBackupVerificationRequest(
                    context="cm",
                    backup_record_id="backup-gate-cm-prod-1",
                ),
            )

        run_verification_mock.assert_not_called()

    def test_verification_denial_records_failure_and_preserves_authorization_reason(self) -> None:
        from control_plane.durable_operation_authorization import (
            DurableOperationAuthorizationDeniedError,
        )

        refusal = DurableOperationAuthorizationDeniedError(
            code="operation_authorization_revoked", message="fixture denial"
        )
        store = self._record_store()
        store.read_backup_gate_record.return_value = _passing_backup_record()
        with (
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_source.read_dokploy_config",
                return_value=("fixture", "fixture"),
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_post_deploy.run_compose_odoo_backup_verification",
                side_effect=refusal,
            ),
        ):
            with self.assertRaises(DurableOperationAuthorizationDeniedError) as caught:
                execute_odoo_prod_backup_verification(
                    control_plane_root=Path("."),
                    record_store=store,
                    request=OdooProdBackupVerificationRequest(
                        context="cm", backup_record_id="backup-gate-cm-prod-1"
                    ),
                    runtime_values=_runtime_values(),
                )
        self.assertIs(caught.exception, refusal)
        record = store.write_backup_gate_record.call_args.args[0]
        self.assertEqual(record.status, "fail")
        self.assertEqual(record.evidence["backup_record_id"], "backup-gate-cm-prod-1")

    def test_backup_verification_redacts_provider_failure(self) -> None:
        record_store = self._record_store()
        record_store.read_backup_gate_record.return_value = _passing_backup_record()

        with (
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_source.read_dokploy_config",
                return_value=("https://dokploy.example", "token"),
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.dokploy_post_deploy.run_compose_odoo_backup_verification",
                side_effect=click.ClickException(
                    "failed reading /volumes/data/private tenant backup with token=secret"
                ),
            ),
            patch(
                "control_plane.workflows.odoo_prod_backup_gate.control_plane_runtime_environments.resolve_site_runtime_environment",
                return_value=_site_environment(_runtime_values()),
            ),
        ):
            result = execute_odoo_prod_backup_verification(
                control_plane_root=Path("/control-plane"),
                record_store=record_store,
                request=OdooProdBackupVerificationRequest(
                    context="cm",
                    backup_record_id="backup-gate-cm-prod-1",
                ),
            )

        self.assertEqual(result.verification_status, "fail")
        self.assertEqual(result.failure_code, "provider_verification_failed")
        self.assertNotIn("private", result.model_dump_json())
        self.assertNotIn("secret", result.model_dump_json())


if __name__ == "__main__":
    unittest.main()


class OdooProdBackupGateRuntimeValuesTests(unittest.TestCase):
    def test_a_platform_credential_refusal_keeps_its_key_and_source(self) -> None:
        refusal = runtime_platform_credentials.PlatformCredentialRefusedError(
            target="cm/prod",
            findings=(
                runtime_platform_credentials.PlatformCredentialFinding(
                    key="DOKPLOY_TOKEN", reason="platform_credential_key", source="lane record"
                ),
            ),
        )
        with patch(
            "control_plane.workflows.odoo_prod_backup_gate.control_plane_runtime_environments.resolve_site_runtime_environment",
            side_effect=refusal,
        ):
            with self.assertRaises(runtime_platform_credentials.PlatformCredentialRefusedError):
                resolve_backup_runtime_values(
                    control_plane_root=Path("/control-plane"), context="cm", instance="prod"
                )
