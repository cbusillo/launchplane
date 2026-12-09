import json
import unittest
from datetime import UTC, datetime, timedelta
from email.message import Message
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import Mock, patch

import click

from control_plane.contracts.outbox_delivery import (
    OutboxDeliveryRecord,
    build_outbox_delivery_id,
    build_outbox_dedupe_key,
)
from control_plane import outbox_worker
from control_plane.outbox_worker import OutboxWorkerStepResult, run_outbox_worker_once
from control_plane.storage.postgres import PostgresRecordStore


def _sqlite_database_url(database_path: Path) -> str:
    return f"sqlite+pysqlite:///{database_path}"


def _workflow_delivery() -> OutboxDeliveryRecord:
    dedupe_key = build_outbox_dedupe_key(
        kind="github_workflow_dispatch",
        parts=("example-product", "example-context", "deploy.yml", "main", "false", "patch"),
    )
    return OutboxDeliveryRecord(
        delivery_id=build_outbox_delivery_id(
            kind="github_workflow_dispatch",
            dedupe_key=dedupe_key,
        ),
        kind="github_workflow_dispatch",
        aggregate_type="generic_web_promotion_workflow",
        aggregate_id="example-product:example-context",
        dedupe_key=dedupe_key,
        created_at="2026-07-13T00:00:00Z",
        updated_at="2026-07-13T00:00:00Z",
        next_attempt_at="2026-07-13T00:00:00Z",
        payload={
            "repository": "example/repo",
            "workflow_id": "deploy.yml",
            "ref": "main",
            "inputs": {"dry_run": "false", "bump": "patch"},
            "previous_run_ids": [100],
            "dispatch_started_at": "2026-07-13T00:00:00Z",
            "credential_context": "example-context",
            "observe_timeout_seconds": 0,
        },
    )


class OutboxWorkerTests(unittest.TestCase):
    def test_concurrent_workflow_runs_reconcile_only_the_original_dispatch_title(self) -> None:
        from control_plane.workflows.generic_web_promotion_workflow import (
            _workflow_provider_operation_key,
            dispatch_generic_web_promotion_workflow_delivery,
        )

        record = _workflow_delivery()
        title = "fixture-operation-35"
        record = record.model_copy(
            update={
                "state": "reconcile_required",
                "provider_operation_key": _workflow_provider_operation_key(
                    repository="example/repo",
                    workflow_id="deploy.yml",
                    ref="main",
                    dispatch_started_at="2026-07-13T00:00:00Z",
                    inputs={"dry_run": "false", "bump": "patch"},
                ),
                "payload": {**record.payload, "expected_run_title": title},
            }
        )
        runs = [
            {"id": identifier, "created_at": "2026-07-13T00:00:01Z", "display_title": name}
            for identifier, name in ((101, "another-operation"), (102, title))
        ]
        with (
            patch(
                "control_plane.workflows.generic_web_promotion_workflow.resolve_launchplane_github_token",
                return_value="synthetic-token",
            ),
            patch(
                "control_plane.workflows.generic_web_promotion_workflow.github_api_request",
                return_value={"workflow_runs": runs},
            ) as api,
        ):
            result = dispatch_generic_web_promotion_workflow_delivery(
                record=record,
                control_plane_root=Path("."),
                mark_provider_started=lambda *_: self.fail(
                    "An original dispatch must not be replaced."
                ),
            )
        self.assertEqual(result.state, "delivered")
        self.assertEqual(result.external_id, "102")
        self.assertEqual(result.provider_operation_key, record.provider_operation_key)
        self.assertFalse(any(call.kwargs.get("method") == "POST" for call in api.call_args_list))

    def test_secondary_rate_limit_waits_for_github_and_logs_quota_without_token(self) -> None:
        headers = Message()
        headers["Retry-After"] = "600"
        headers["X-RateLimit-Remaining"] = "4000"
        refusal = HTTPError(
            "https://api.github.com/repos/example/repo/actions/workflows/deploy.yml/runs",
            403,
            "Forbidden",
            headers,
            BytesIO(json.dumps({"message": "You have exceeded a secondary rate limit."}).encode()),
        )
        with TemporaryDirectory() as temporary_directory_name:
            store = PostgresRecordStore(
                database_url=_sqlite_database_url(
                    Path(temporary_directory_name) / "launchplane.sqlite3"
                )
            )
            store.ensure_schema()
            delivery = _workflow_delivery()
            payload = {k: v for k, v in delivery.payload.items() if k != "previous_run_ids"}
            delivery = delivery.model_copy(update={"payload": payload})
            store.write_outbox_delivery_record(delivery)
            refused_at = datetime.now(UTC)
            with (
                patch(
                    "control_plane.workflows.generic_web_promotion_workflow.resolve_launchplane_github_token",
                    return_value="synthetic-delivery-token",
                ),
                patch("control_plane.workflows.launchplane.urlopen", side_effect=refusal),
                self.assertLogs("control_plane.workflows.launchplane", level="WARNING") as logs,
            ):
                run_outbox_worker_once(
                    record_store=store,
                    control_plane_root=Path("."),
                    lease_owner="worker-a",
                )
            loaded = store.read_outbox_delivery_record(delivery.delivery_id)
            store.close()

        retry_at = datetime.fromisoformat(loaded.next_attempt_at.replace("Z", "+00:00"))
        self.assertEqual(loaded.state, "pending")
        self.assertEqual(loaded.provider_operation_key, "")
        self.assertGreaterEqual(
            retry_at, refused_at.replace(microsecond=0) + timedelta(seconds=600)
        )
        refusal_log = "\n".join(logs.output)
        self.assertIn("status=403", refusal_log)
        self.assertIn("secondary_rate_limit=True", refusal_log)
        self.assertIn('"retry-after": "600"', refusal_log)
        self.assertNotIn("synthetic-delivery-token", refusal_log)

    def test_transient_github_failure_schedules_bounded_retry(self) -> None:
        with TemporaryDirectory() as temporary_directory_name:
            store = PostgresRecordStore(
                database_url=_sqlite_database_url(
                    Path(temporary_directory_name) / "launchplane.sqlite3"
                )
            )
            store.ensure_schema()
            delivery = _workflow_delivery()
            store.write_outbox_delivery_record(delivery)

            def github_request(
                *,
                path: str,
                token: str,
                method: str = "GET",
                body: dict[str, object] | None = None,
            ) -> dict[str, Any] | None:
                del path, token, method, body
                try:
                    raise OSError("temporary network failure")
                except OSError as cause:
                    raise click.ClickException("GitHub request failed") from cause

            with (
                patch.object(
                    store,
                    "_database_mutation_timestamp",
                    side_effect=lambda _session: "2026-07-13T00:00:01Z",
                ),
                patch(
                    "control_plane.workflows.generic_web_promotion_workflow.resolve_launchplane_github_token",
                    return_value="github-token",
                ),
                patch(
                    "control_plane.workflows.generic_web_promotion_workflow.github_api_request",
                    side_effect=github_request,
                ),
            ):
                worker_result = run_outbox_worker_once(
                    record_store=store,
                    control_plane_root=Path("."),
                    lease_owner="worker-a",
                )
            loaded = store.read_outbox_delivery_record(delivery.delivery_id)
            early_claim = store.claim_next_outbox_delivery_record(
                lease_owner="worker-b",
                now="2026-07-13T00:00:05Z",
            )
            retry_claim = store.claim_next_outbox_delivery_record(
                lease_owner="worker-b",
                now="2026-07-13T00:00:06Z",
            )
            store.close()

        self.assertEqual(worker_result.status, "pending")
        self.assertEqual(loaded.state, "pending")
        self.assertEqual(loaded.attempt, 1)
        self.assertEqual(loaded.error_code, "github_provider_error")
        self.assertEqual(loaded.next_attempt_at, "2026-07-13T00:00:06Z")
        self.assertEqual(early_claim.status, "empty")
        self.assertEqual(retry_claim.status, "claimed")
        assert retry_claim.record is not None
        self.assertEqual(retry_claim.record.attempt, 2)

    def test_crash_before_send_leaves_pending_delivery_for_later_worker(self) -> None:
        with TemporaryDirectory() as temporary_directory_name:
            store = PostgresRecordStore(
                database_url=_sqlite_database_url(
                    Path(temporary_directory_name) / "launchplane.sqlite3"
                )
            )
            store.ensure_schema()
            delivery = _workflow_delivery()
            store.write_outbox_delivery_record(delivery)

            loaded = store.read_outbox_delivery_record(delivery.delivery_id)
            requests: list[tuple[str, str]] = []
            posted = False

            def github_request(
                *,
                path: str,
                token: str,
                method: str = "GET",
                body: dict[str, object] | None = None,
            ) -> dict[str, Any] | None:
                nonlocal posted
                del token, body
                requests.append((method, path))
                if method == "POST":
                    posted = True
                    return None
                if not posted:
                    return {"workflow_runs": []}
                return {
                    "workflow_runs": [
                        {
                            "id": 101,
                            "html_url": "https://github.example/actions/runs/101",
                            "status": "queued",
                            "created_at": "2026-07-13T00:00:00Z",
                        }
                    ]
                }

            with (
                patch(
                    "control_plane.workflows.generic_web_promotion_workflow.resolve_launchplane_github_token",
                    return_value="github-token",
                ),
                patch(
                    "control_plane.workflows.generic_web_promotion_workflow.github_api_request",
                    side_effect=github_request,
                ),
            ):
                worker_result = run_outbox_worker_once(
                    record_store=store,
                    control_plane_root=Path("."),
                    lease_owner="worker-a",
                )
            store.close()

        self.assertEqual(loaded.state, "pending")
        self.assertEqual(worker_result.status, "delivered")
        self.assertEqual([method for method, _path in requests], ["POST", "GET", "DELETE"])

    def test_crash_after_send_reconciles_existing_workflow_run_before_resend(self) -> None:
        with TemporaryDirectory() as temporary_directory_name:
            store = PostgresRecordStore(
                database_url=_sqlite_database_url(
                    Path(temporary_directory_name) / "launchplane.sqlite3"
                )
            )
            store.ensure_schema()
            delivery = _workflow_delivery()
            store.write_outbox_delivery_record(delivery)
            claimed = store.claim_next_outbox_delivery_record(
                lease_owner="worker-a",
                now="2026-07-13T00:00:01Z",
            )
            assert claimed.record is not None
            with patch.object(
                store,
                "_database_mutation_timestamp",
                return_value="2026-07-13T00:00:02Z",
            ):
                store.mark_outbox_delivery_provider_started(
                    record=claimed.record,
                    lease_owner="worker-a",
                    provider_operation_key="github_workflow_dispatch:example/repo:deploy.yml:main:2026-07-13T00:00:00Z:bump=patch|dry_run=false",
                    provider_id="github",
                    updated_at="2026-07-13T00:00:01Z",
                )
            with patch.object(
                store,
                "_database_mutation_timestamp",
                side_effect=lambda _session: "2026-07-13T00:10:00Z",
            ):
                requests: list[tuple[str, str]] = []

                def github_request(
                    *,
                    path: str,
                    token: str,
                    method: str = "GET",
                    body: dict[str, object] | None = None,
                ) -> dict[str, Any] | None:
                    del token, body
                    requests.append((method, path))
                    if method == "POST":
                        self.fail("reconciliation must not resend workflow_dispatch")
                    return {
                        "workflow_runs": [
                            {
                                "id": 101,
                                "html_url": "https://github.example/actions/runs/101",
                                "status": "queued",
                                "created_at": "2026-07-13T00:00:00Z",
                            }
                        ]
                    }

                with (
                    patch(
                        "control_plane.workflows.generic_web_promotion_workflow.resolve_launchplane_github_token",
                        return_value="github-token",
                    ),
                    patch(
                        "control_plane.workflows.generic_web_promotion_workflow.github_api_request",
                        side_effect=github_request,
                    ),
                ):
                    worker_result = run_outbox_worker_once(
                        record_store=store,
                        control_plane_root=Path("."),
                        lease_owner="worker-b",
                    )
            loaded = store.read_outbox_delivery_record(delivery.delivery_id)
            store.close()

        self.assertEqual(worker_result.status, "delivered")
        self.assertEqual(loaded.state, "delivered")
        self.assertEqual(loaded.provider_id, "github")
        self.assertEqual(loaded.external_id, "101")
        self.assertEqual(loaded.payload["run_status"], "queued")
        self.assertEqual(loaded.payload["run_conclusion"], "")
        self.assertEqual([method for method, _path in requests], ["GET", "DELETE"])

    def test_fresh_dispatch_mint_failure_retries_before_any_provider_effect(self) -> None:
        from control_plane.launchplane_github_delivery import DeliveryGitHubTokenUnavailable
        from control_plane.workflows.generic_web_promotion_workflow import (
            dispatch_generic_web_promotion_workflow_delivery,
        )

        error = DeliveryGitHubTokenUnavailable("Temporary provider outage")
        error.__cause__ = TimeoutError("provider timeout")

        def started(_record: OutboxDeliveryRecord, _operation_key: str, _provider_id: str) -> None:
            self.fail("Mint failure must not start a provider operation")

        with (
            patch(
                "control_plane.workflows.generic_web_promotion_workflow.resolve_launchplane_github_token",
                side_effect=error,
            ) as resolver,
            patch(
                "control_plane.workflows.generic_web_promotion_workflow.github_api_request"
            ) as provider,
        ):
            result = dispatch_generic_web_promotion_workflow_delivery(
                record=_workflow_delivery(),
                control_plane_root=Path("."),
                mark_provider_started=started,
            )
        self.assertEqual(result.state, "pending")
        self.assertEqual(result.provider_operation_key, "")
        self.assertTrue(resolver.call_args.kwargs["retry_provider_errors"])
        provider.assert_not_called()

    def test_missing_or_temporary_mint_failure_keeps_existing_dispatch_reconcilable(self) -> None:
        from control_plane.launchplane_github_delivery import DeliveryGitHubTokenUnavailable
        from control_plane.workflows.generic_web_promotion_workflow import (
            dispatch_generic_web_promotion_workflow_delivery,
        )

        temporary = DeliveryGitHubTokenUnavailable("Temporary provider outage")
        temporary.__cause__ = RuntimeError("provider outage")
        for unavailable in ("", temporary):
            with self.subTest(unavailable=type(unavailable).__name__):
                record = _workflow_delivery().model_copy(
                    update={
                        "state": "reconcile_required",
                        "provider_id": "github",
                        "provider_operation_key": "github_workflow_dispatch:example/repo:deploy.yml:main:2026-07-13T00:00:00Z:bump=patch|dry_run=false",
                    }
                )

                def started(
                    _record: OutboxDeliveryRecord, _operation_key: str, _provider_id: str
                ) -> None:
                    self.fail("A dispatched marker must not dispatch again")

                with (
                    patch(
                        "control_plane.workflows.generic_web_promotion_workflow.resolve_launchplane_github_token",
                        side_effect=[unavailable, "token"],
                    ),
                    patch(
                        "control_plane.workflows.generic_web_promotion_workflow.github_api_request",
                        return_value={
                            "workflow_runs": [
                                {
                                    "id": 101,
                                    "html_url": "https://github.example/actions/runs/101",
                                    "status": "queued",
                                    "created_at": "2026-07-13T00:00:00Z",
                                }
                            ]
                        },
                    ) as provider,
                ):
                    retried = dispatch_generic_web_promotion_workflow_delivery(
                        record=record, control_plane_root=Path("."), mark_provider_started=started
                    )
                    self.assertEqual(retried.state, "pending")
                    self.assertEqual(retried.provider_operation_key, record.provider_operation_key)
                    provider.assert_not_called()
                    reconciled = dispatch_generic_web_promotion_workflow_delivery(
                        record=retried, control_plane_root=Path("."), mark_provider_started=started
                    )
                self.assertEqual(reconciled.state, "delivered")
                self.assertEqual(reconciled.external_id, "101")
                self.assertEqual(
                    [call.kwargs.get("method", "GET") for call in provider.call_args_list],
                    ["GET", "DELETE"],
                )
                self.assertEqual(provider.call_args_list[0].kwargs.get("method", "GET"), "GET")

    def test_provider_marker_without_visible_run_never_resends_dispatch(self) -> None:
        with TemporaryDirectory() as temporary_directory_name:
            store = PostgresRecordStore(
                database_url=_sqlite_database_url(
                    Path(temporary_directory_name) / "launchplane.sqlite3"
                )
            )
            store.ensure_schema()
            delivery = _workflow_delivery()
            store.write_outbox_delivery_record(delivery)
            claimed = store.claim_next_outbox_delivery_record(
                lease_owner="worker-a",
                now="2026-07-13T00:00:01Z",
            )
            assert claimed.record is not None
            with patch.object(
                store,
                "_database_mutation_timestamp",
                return_value="2026-07-13T00:00:02Z",
            ):
                store.mark_outbox_delivery_provider_started(
                    record=claimed.record,
                    lease_owner="worker-a",
                    provider_operation_key=(
                        "github_workflow_dispatch:example/repo:deploy.yml:main:"
                        "2026-07-13T00:00:00Z:bump=patch|dry_run=false"
                    ),
                    provider_id="github",
                    updated_at="2026-07-13T00:00:01Z",
                )
            requests: list[tuple[str, str]] = []

            def github_request(
                *,
                path: str,
                token: str,
                method: str = "GET",
                body: dict[str, object] | None = None,
            ) -> dict[str, Any] | None:
                del token, body
                requests.append((method, path))
                if method == "POST":
                    self.fail("a persisted provider marker must never resend workflow_dispatch")
                return {"workflow_runs": []}

            with (
                patch.object(
                    store,
                    "_database_mutation_timestamp",
                    side_effect=lambda _session: "2026-07-13T00:10:00Z",
                ),
                patch(
                    "control_plane.workflows.generic_web_promotion_workflow.resolve_launchplane_github_token",
                    return_value="github-token",
                ),
                patch(
                    "control_plane.workflows.generic_web_promotion_workflow.github_api_request",
                    side_effect=github_request,
                ),
            ):
                worker_result = run_outbox_worker_once(
                    record_store=store,
                    control_plane_root=Path("."),
                    lease_owner="worker-b",
                )
            loaded = store.read_outbox_delivery_record(delivery.delivery_id)
            store.close()

        self.assertEqual(worker_result.status, "reconcile_required")
        self.assertEqual(loaded.state, "reconcile_required")
        self.assertEqual(loaded.action, "workflow_dispatch_in_doubt")
        self.assertEqual(loaded.error_code, "workflow_run_not_observed")
        self.assertEqual([method for method, _path in requests], ["GET", "DELETE"])

    def test_authorization_recovery_alert_is_completed_without_provider_access(self) -> None:
        with TemporaryDirectory() as temporary_directory_name:
            store = PostgresRecordStore(
                database_url=_sqlite_database_url(
                    Path(temporary_directory_name) / "launchplane.sqlite3"
                )
            )
            store.ensure_schema()
            dedupe_key = build_outbox_dedupe_key(
                kind="operator_authorization_recovery_alert",
                parts=("challenge-1", "candidate-1"),
            )
            delivery = OutboxDeliveryRecord(
                delivery_id=build_outbox_delivery_id(
                    kind="operator_authorization_recovery_alert", dedupe_key=dedupe_key
                ),
                kind="operator_authorization_recovery_alert",
                aggregate_type="authorization_recovery",
                aggregate_id="challenge-1",
                dedupe_key=dedupe_key,
                created_at="2026-08-25T00:00:00Z",
                updated_at="2026-08-25T00:00:00Z",
                next_attempt_at="2026-08-25T00:00:00Z",
                payload={"event": "authorization_recovery_applied", "challenge_id": "challenge-1"},
            )
            store.write_outbox_delivery_record(delivery)
            result = run_outbox_worker_once(
                record_store=store,
                control_plane_root=Path("."),
                lease_owner="worker-a",
            )
            completed = store.read_outbox_delivery_record(delivery.delivery_id)
            store.close()

        self.assertEqual(result.status, "delivered")
        self.assertEqual(completed.state, "delivered")
        self.assertEqual(completed.action, "recorded_local_authorization_recovery_alert")


class OutboxWorkerLoopTests(unittest.TestCase):
    def test_a_slow_addon_scan_does_not_hold_queued_deliveries_to_one_per_scan(self) -> None:
        clock = [0.0]
        events: list[str] = []
        pending = ["first", "second", "third"]

        def slow_scan(*_: object, **__: object) -> tuple[str, ...]:
            events.append("scan")
            clock[0] += 3 * outbox_worker.ADDON_RUNNER_SCAN_SECONDS
            return ()

        def deliver(**_: object) -> OutboxWorkerStepResult:
            clock[0] += 1
            if not pending:
                return OutboxWorkerStepResult(status="idle")
            events.append(pending.pop(0))
            return OutboxWorkerStepResult(status="delivered")

        def sleep(seconds: float) -> None:
            clock[0] += seconds

        store: Any = Mock(spec=PostgresRecordStore)
        with (
            patch.object(outbox_worker, "request_addon_runner_containers", side_effect=slow_scan),
            patch.object(outbox_worker, "run_outbox_worker_once", side_effect=deliver),
            patch("control_plane.outbox_worker.time.monotonic", side_effect=lambda: clock[0]),
            patch("control_plane.outbox_worker.time.sleep", side_effect=sleep),
        ):
            outbox_worker.run_outbox_worker_loop(
                record_store=store,
                control_plane_root=Path("."),
                lease_owner="worker-a",
                should_stop=lambda: events.count("scan") >= 2,
            )

        self.assertEqual(events, ["scan", "first", "second", "third", "scan"])


if __name__ == "__main__":
    unittest.main()
