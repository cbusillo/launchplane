"""Service-owned recovery; missing or uncertain effects keep the testing lane fenced."""

from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
import hashlib
import logging
import re
from pathlib import Path
from typing import Protocol, cast
from time import monotonic

from pydantic import BaseModel

from control_plane.contracts.dokploy_target_record import DokployTargetRecord
from control_plane.contracts.deployment_record import DeploymentRecord
from control_plane.contracts.dokploy_target_id_record import DokployTargetIdRecord
from control_plane.contracts.durable_operation_authorization import (
    DurableOperationCancellation,
    DurableOperationReconciliationAttestation,
)
from control_plane.contracts.odoo_stable_target_replacement_operation import (
    OdooStableTargetReplacementOperationRecord,
)
from control_plane.contracts.product_profile_record import LaunchplaneProductProfileRecord
from control_plane.contracts.product_reconcile import ProductReconcileTarget
from control_plane.contracts.testing_replacement_recovery import (
    TestingReplacementEffect,
    TestingReplacementRecoveryJournal,
)
from control_plane.dokploy import api, source
from control_plane.contracts.odoo_testing_source import NATIVE_TESTING_COPY_ARTIFACT_BYTES
from control_plane.contracts.odoo_testing_source import NATIVE_TESTING_SOURCE_BOUND_CHECKPOINT
from control_plane.launchplane_reconcile_authorization import (
    launchplane_reconcile_authorization_allows,
)
from control_plane.timestamps import utc_now_timestamp
from control_plane.contracts.canonical_json import nonvalidating_compact_sorted_json_sha256


class TestingRecoveryStore(Protocol):
    def list_deployment_records(
        self,
        *,
        context_name: str = "",
        instance_name: str = "",
        artifact_id: str = "",
        source_git_ref: str = "",
        limit: int | None = None,
    ) -> tuple[DeploymentRecord, ...]: ...
    def read_product_profile_record(self, product: str) -> LaunchplaneProductProfileRecord: ...
    def read_dokploy_target_record(
        self, *, context_name: str, instance_name: str
    ) -> DokployTargetRecord: ...
    def read_dokploy_target_id_record(
        self, *, context_name: str, instance_name: str
    ) -> DokployTargetIdRecord: ...
    def read_odoo_stable_target_replacement_operation_record(
        self, operation_id: str
    ) -> OdooStableTargetReplacementOperationRecord: ...
    def list_odoo_stable_target_replacement_operation_records(
        self, *, instance_name: str = "", statuses: tuple[str, ...] = (), limit: int | None = None
    ) -> tuple[OdooStableTargetReplacementOperationRecord, ...]: ...
    def complete_odoo_stable_target_replacement_operation_record(
        self, *, record: OdooStableTargetReplacementOperationRecord, lease_owner: str
    ) -> bool: ...
    def cancel_pending_odoo_stable_target_replacement_operation_record(
        self,
        record: OdooStableTargetReplacementOperationRecord,
        *,
        expected_record: OdooStableTargetReplacementOperationRecord | None = None,
    ) -> bool: ...
    def testing_replacement_execution_lock(
        self, operation_id: str
    ) -> AbstractContextManager[Callable[[], None] | None]: ...
    def supersede_disposable_testing_replacement(
        self, expected: OdooStableTargetReplacementOperationRecord
    ) -> bool: ...

    def request_product_reconcile(
        self, target: ProductReconcileTarget, requested_at: str
    ) -> object: ...


def recovery_binding_fingerprint(bindings: Sequence[object]) -> str:
    return nonvalidating_compact_sorted_json_sha256(bindings)


def source_exceeds_current_capacity(journal: TestingReplacementRecoveryJournal) -> bool:
    if journal.inspection.get("native_source_result") != "source_exceeds_bound":
        return False
    try:
        previous_capacity = int(journal.inspection["native_source_bound_bytes"])
    except (KeyError, ValueError):
        return True
    return previous_capacity <= 0 or NATIVE_TESTING_COPY_ARTIFACT_BYTES <= previous_capacity


FRESH_TESTING_INTENT_BINDING_PREFIX = "fresh-intent-v2:"


def current_binding_fingerprint(
    store: TestingRecoveryStore, operation: OdooStableTargetReplacementOperationRecord
) -> str:
    bindings: list[BaseModel] = [
        store.read_product_profile_record(operation.product),
        store.read_dokploy_target_record(
            context_name=operation.context, instance_name=operation.instance
        ),
        store.read_dokploy_target_id_record(
            context_name=operation.context, instance_name=operation.instance
        ),
    ]
    from control_plane.odoo_testing_restore import (
        read_current_testing_generation,
        fresh_testing_authority_sha256,
    )

    generation = read_current_testing_generation(
        store, product=operation.product, context=operation.context, instance=operation.instance
    )
    if generation is not None:
        legacy = bool(
            operation.recovery_journal
            and operation.recovery_journal.attempt == operation.attempt
            and not operation.recovery_journal.target_fingerprint.startswith(
                FRESH_TESTING_INTENT_BINDING_PREFIX
            )
        )
        digest = fresh_testing_authority_sha256(
            store,
            generation,
            include_override_results=legacy,
        )
        return digest if legacy else FRESH_TESTING_INTENT_BINDING_PREFIX + digest
    return recovery_binding_fingerprint(
        [item.model_dump(mode="json", exclude_none=True) for item in bindings]
    )


def service_testing_operation(operation: OdooStableTargetReplacementOperationRecord) -> bool:
    authorization = operation.authorization
    return (
        operation.instance == "testing"
        and authorization is not None
        and authorization.grant == "launchplane_reconcile"
        and not authorization.release_decision_record_id
        and operation.request.strategy == "recreate-in-place"
        and operation.request.data_source_mode in {"existing", "upstream_restore"}
    )


def _now() -> str:
    return utc_now_timestamp()


@contextmanager
def guard_testing_replacement(
    store: TestingRecoveryStore,
    operation: OdooStableTargetReplacementOperationRecord,
    lease_owner: str,
    authorization_checkpoint: Callable[[str], None],
) -> Iterator[Callable[[str], None]]:
    """The worker keeps exclusion through effects and the final inventory commit.

    A dispatch intent commits before HTTP. Lost responses are never acknowledged;
    a timeout is not proof that the remote job ended or that a write did not happen.
    """
    with store.testing_replacement_execution_lock(operation.operation_id) as check_lock:
        if check_lock is None:
            raise RuntimeError("The testing replacement still has an execution owner.")
        journal: TestingReplacementRecoveryJournal | None = None
        non_use_revoked = False

        def initialize() -> TestingReplacementRecoveryJournal:
            nonlocal journal
            if journal is None:
                journal = TestingReplacementRecoveryJournal(
                    attempt=operation.attempt,
                    target_fingerprint=current_binding_fingerprint(store, operation),
                    target_id=store.read_dokploy_target_id_record(
                        context_name=operation.context,
                        instance_name=operation.instance,
                    ).target_id,
                )
            return journal

        def save() -> None:
            check_lock()
            current = store.read_odoo_stable_target_replacement_operation_record(
                operation.operation_id
            )
            if current.attempt != operation.attempt or current.status != "running":
                raise RuntimeError("Testing replacement lost its execution generation.")
            if (
                journal is not None
                and current_binding_fingerprint(store, current) != journal.target_fingerprint
            ):
                raise RuntimeError("Testing replacement product or target binding changed.")
            if not store.complete_odoo_stable_target_replacement_operation_record(
                record=current.model_copy(update={"recovery_journal": journal}),
                lease_owner=lease_owner,
            ):
                raise RuntimeError("Testing replacement lost its live lease.")

        def checkpoint(name: str) -> None:
            nonlocal journal
            authorization_checkpoint(name)
            journal = initialize()
            if name == NATIVE_TESTING_SOURCE_BOUND_CHECKPOINT:
                journal = journal.model_copy(
                    update={
                        "inspection": {
                            **journal.inspection,
                            "native_source_result": "source_exceeds_bound",
                            "native_source_bound_bytes": str(NATIVE_TESTING_COPY_ARTIFACT_BYTES),
                        }
                    }
                )
            if name == "target_replacement_records_commit":
                # An interrupted publication cannot be classified as safe to retry.
                journal = journal.model_copy(
                    update={
                        "effects": (
                            *journal.effects,
                            TestingReplacementEffect(
                                reference=f"{operation.operation_id}:{operation.attempt}:records",
                                path="records_commit",
                                dispatched_at=_now(),
                            ),
                        )
                    }
                )
            save()

        def observe(
            host: str, path: str, payload: api.JsonObject, dispatch: Callable[[], api.JsonValue]
        ) -> api.JsonValue:
            nonlocal journal, non_use_revoked
            authorization_checkpoint(path)
            # Revoke lifetime non-use before any dispatch, including lost replies.
            invalidate = getattr(store, "invalidate_testing_non_use", None)
            if callable(invalidate) and not non_use_revoked:
                invalidate(operation.product, operation.context)
                non_use_revoked = True
            # Filesystem rehearsals have no generation-lifetime proof producer.
            journal = initialize()
            provider_fingerprint = recovery_binding_fingerprint([host.rstrip("/")])
            if (
                journal.provider_fingerprint
                and journal.provider_fingerprint != provider_fingerprint
            ):
                raise RuntimeError("Testing replacement provider authority changed.")
            journal = journal.model_copy(update={"provider_fingerprint": provider_fingerprint})
            target_id = str(payload.get("composeId") or payload.get("applicationId") or "")
            if target_id and target_id != journal.target_id:
                raise RuntimeError("Testing replacement provider target changed.")
            upload_index = (
                next(
                    (
                        index
                        for index, item in enumerate(journal.effects)
                        if item.path == api.NATIVE_TESTING_CHUNK_UPLOAD_PATH
                    ),
                    None,
                )
                if path == api.NATIVE_TESTING_CHUNK_UPLOAD_PATH
                else None
            )
            reference = (
                journal.effects[upload_index].reference
                if upload_index is not None
                else f"{operation.operation_id}:{operation.attempt}:{len(journal.effects)}"
            )
            title = ""
            if path in {"/api/compose.deploy", "/api/compose.redeploy"}:
                title = f"launchplane-testing-{hashlib.sha256(reference.encode()).hexdigest()}"
                payload["title"] = title
            effect = TestingReplacementEffect(
                reference=reference,
                path=path,
                dispatched_at=_now(),
                target_id=target_id,
                schedule_id=str(payload.get("scheduleId") or ""),
                deployment_title=title,
            )
            effects = list(journal.effects)
            if upload_index is not None:
                effects[upload_index] = effect
                effect_index = upload_index
            else:
                effect_index = len(effects)
                effects.append(effect)
            # All chunk writes share one aggregate delivery effect. Its flag
            # always describes the current synchronous upload, avoiding a growing
            # journal while retaining uncertain-dispatch fencing.
            journal = journal.model_copy(update={"effects": tuple(effects)})
            save()
            try:
                response = dispatch()
            except Exception as error:
                if path == api.NATIVE_TESTING_CHUNK_UPLOAD_PATH and getattr(
                    error, "provider_effect_terminal", False
                ):
                    effects = list(journal.effects)
                    effects[effect_index] = effect.model_copy(update={"acknowledged": True})
                    journal = journal.model_copy(update={"effects": tuple(effects)})
                    save()
                raise
            schedule_id = effect.schedule_id
            if path == "/api/schedule.create" and isinstance(response, dict):
                schedule_id = api.schedule_key(response)
            acknowledged = effect.model_copy(
                update={"acknowledged": True, "schedule_id": schedule_id}
            )
            effects = list(journal.effects)
            effects[effect_index] = acknowledged
            journal = journal.model_copy(update={"effects": tuple(effects)})
            save()
            return response

        with api.observe_dokploy_mutations(observe):
            yield checkpoint


# Only these acknowledged calls are synchronous terminal writes. New provider
# capabilities must earn a classifier; an unknown endpoint stays fenced.
_SYNCHRONOUS_PATHS = frozenset(
    {
        "/api/compose.update",
        "/api/domain.create",
        "/api/domain.update",
        "/api/compose.getConvertedCompose",
        "/api/schedule.create",
        "/api/schedule.update",
        "/api/schedule.delete",
        # The fixed writer supplies a completion witness after closing the file.
        # Retry still independently inspects the original receiver bytes.
        # An unacknowledged upload remains fenced just like other lost replies.
        api.NATIVE_TESTING_CHUNK_UPLOAD_PATH,
    }
)
_TERMINAL_PROVIDER_STATUSES = frozenset({"done", "error"})


def _queue_idle_for(jobs: api.JsonValue, target_id: str) -> bool:
    if not isinstance(jobs, list):
        return False
    for job in jobs:
        if not isinstance(job, dict) or not isinstance(job.get("data"), dict):
            return False
        data = cast(api.JsonObject, job["data"])
        if data.get("composeId") == target_id and job.get("state") not in {"completed", "failed"}:
            return False
    return True


def _effect_code(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", path).strip("_")


def _unproven_effect_paths(journal: TestingReplacementRecoveryJournal) -> str:
    known_paths = _SYNCHRONOUS_PATHS | {
        "/api/compose.deploy",
        "/api/compose.redeploy",
        "/api/schedule.runManually",
        "records_commit",
    }
    paths = sorted(
        {
            _effect_code(effect.path) if effect.path in known_paths else "unlisted"
            for effect in journal.effects
            if not _outcome_provable(effect)
        }
    )
    return f"Unacknowledged effects: {', '.join(paths)}."


def _lost_configuration_write_settles_when_target_quiescent(
    effect: TestingReplacementEffect,
) -> bool:
    return not effect.acknowledged and effect.path == "/api/compose.update"


_LOST_CONFIGURATION_WRITE_PROVIDER_PROCESSING_BOUND_SECONDS = 600


def _lost_configuration_write_past_provider_processing(effect: TestingReplacementEffect) -> bool:
    dispatched_at = _timestamp(effect.dispatched_at)
    return (
        dispatched_at is not None
        and datetime.now(UTC).timestamp() - dispatched_at
        >= _LOST_CONFIGURATION_WRITE_PROVIDER_PROCESSING_BOUND_SECONDS
    )


def _outcome_provable(effect: TestingReplacementEffect) -> bool:
    if effect.acknowledged or _lost_configuration_write_settles_when_target_quiescent(effect):
        return True
    if effect.path == "/api/schedule.runManually":
        return bool(effect.schedule_id)
    return effect.path in {"/api/compose.deploy", "/api/compose.redeploy"} and bool(
        effect.deployment_title
    )


def _timestamp(value: str) -> float | None:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


_JOURNAL_STAMP_RESOLUTION_SECONDS = 1


def _only_trigger_to_its_schedule(
    journal: TestingReplacementRecoveryJournal, effect: TestingReplacementEffect
) -> bool:
    return [item.schedule_id for item in journal.effects if item.path == effect.path].count(
        effect.schedule_id
    ) == 1


def _trigger_window_starts_after_operation_with_ahead_provider_clock(
    operation: OdooStableTargetReplacementOperationRecord, effect: TestingReplacementEffect
) -> bool:
    dispatched_at = _timestamp(effect.dispatched_at)
    started_at = _timestamp(operation.started_at)
    if dispatched_at is None or started_at is None:
        return False
    return (
        dispatched_at
        - 2 * api.DOKPLOY_SCHEDULE_START_CLOCK_SKEW_SECONDS
        - _JOURNAL_STAMP_RESOLUTION_SECONDS
        >= started_at
    )


def _every_run_identified_and_dated(history: list[api.JsonObject]) -> bool:
    return all(
        api.deployment_key(run) and api.deployment_created_at(run) is not None for run in history
    )


def _lost_trigger_started_exactly_one_run(
    operation: OdooStableTargetReplacementOperationRecord,
    effect: TestingReplacementEffect,
    history: list[api.JsonObject],
) -> bool:
    assert operation.recovery_journal is not None
    if not (
        _only_trigger_to_its_schedule(operation.recovery_journal, effect)
        and _trigger_window_starts_after_operation_with_ahead_provider_clock(operation, effect)
        and _every_run_identified_and_dated(history)
    ):
        return False
    dispatched_at = _timestamp(effect.dispatched_at)
    assert dispatched_at is not None
    candidates = api.triggered_schedule_deployment_candidates(
        deployments=history, before_keys=set(), trigger_started_at=dispatched_at
    )
    return len(candidates) == 1


def inspect_testing_replacement(
    operation: OdooStableTargetReplacementOperationRecord,
    root: Path,
    *,
    deadline_at: float | None = None,
) -> dict[str, str] | None:
    journal = operation.recovery_journal
    if journal is None or journal.attempt != operation.attempt:
        return None
    if source_exceeds_current_capacity(journal):
        return None
    if not all(_outcome_provable(effect) for effect in journal.effects):
        return None
    host, token = source.read_dokploy_config(control_plane_root=root)
    if journal.effects and journal.provider_fingerprint != recovery_binding_fingerprint(
        [host.rstrip("/")]
    ):
        return None

    # Provider identity and the full returned histories must be readable. An empty
    # target history is valid only when there has been no deploy trigger.
    def read(path: str, query: dict[str, str | int]) -> api.JsonValue:
        timeout: float = 60
        if deadline_at is not None:
            timeout = min(5, deadline_at - monotonic())
            if timeout <= 0:
                raise TimeoutError("Testing recovery inspection deadline expired.")
        return api.dokploy_request(
            host=host, token=token, path=path, query=query, timeout_seconds=timeout
        )

    target = read("/api/compose.one", {"composeId": journal.target_id})
    if not isinstance(target, dict) or target.get("composeId") != journal.target_id:
        return None
    raw_history = read("/api/deployment.allByType", {"id": journal.target_id, "type": "compose"})
    if not isinstance(raw_history, list) or any(not isinstance(item, dict) for item in raw_history):
        return None
    history = cast(list[api.JsonObject], raw_history)
    if any(api.deployment_status(item) not in _TERMINAL_PROVIDER_STATUSES for item in history):
        return None
    if not all(effect.acknowledged for effect in journal.effects) and not _queue_idle_for(
        read("/api/deployment.queueList", {}), journal.target_id
    ):
        return None
    inspection = {"target_id": journal.target_id, "state": "quiescent_safe_to_retry"}
    for effect in journal.effects:
        if effect.path in {"/api/compose.deploy", "/api/compose.redeploy"}:
            matched = [item for item in history if item.get("title") == effect.deployment_title]
            if len(matched) != 1 or not api.deployment_key(matched[0]):
                return None
            inspection[effect.reference] = (
                f"deployment:{api.deployment_key(matched[0])}:{api.deployment_status(matched[0])}"
            )
        elif effect.path == "/api/schedule.runManually" or effect.path.startswith("/api/schedule."):
            if effect.path not in _SYNCHRONOUS_PATHS and effect.path != "/api/schedule.runManually":
                return None
            if not effect.schedule_id:
                return None
            schedule = read("/api/schedule.one", {"scheduleId": effect.schedule_id})
            if (
                not isinstance(schedule, dict)
                or api.schedule_key(schedule) != effect.schedule_id
                or schedule.get("enabled") is not False
            ):
                return None
            raw = read("/api/deployment.allByType", {"id": effect.schedule_id, "type": "schedule"})
            if not isinstance(raw, list) or any(
                not isinstance(item, dict)
                or api.deployment_status(item) not in _TERMINAL_PROVIDER_STATUSES
                for item in raw
            ):
                return None
            if effect.path == "/api/schedule.runManually" and not raw:
                return None
            runs = [item for item in raw if isinstance(item, dict)]
            if not effect.acknowledged and not _lost_trigger_started_exactly_one_run(
                operation, effect, runs
            ):
                return None
            inspection[effect.reference] = f"schedule:{effect.schedule_id}:terminal"
        elif effect.path not in _SYNCHRONOUS_PATHS:
            return None
        elif _lost_configuration_write_settles_when_target_quiescent(effect):
            if not _lost_configuration_write_past_provider_processing(effect):
                return None
            inspection[effect.reference] = "configuration_unacknowledged_target_quiescent"
        else:
            inspection[effect.reference] = "configuration_acknowledged"
    return inspection


def testing_replacement_recovery_read(
    store: TestingRecoveryStore,
    operation: OdooStableTargetReplacementOperationRecord,
    root: Path,
    *,
    diagnostics: list[str] | None = None,
) -> dict[str, object]:
    """Classify persisted evidence without publishing or retiring an operation.

    This view contains fixed codes, counts and agreement facts only. Historical
    dispatch references, coordinates and authorization stay inside the service.
    Missing journal is persisted absence, never provider-effect absence.
    """
    journal = operation.recovery_journal
    view: dict[str, object] = {
        "status": "refused",
        "reason": "recovery_scope_unsupported",
        "journal": "present" if journal is not None else "absent",
        "attempt_matches": journal.attempt == operation.attempt if journal else None,
        "binding_matches": None,
        "effect_count": len(journal.effects) if journal else 0,
        "effects_acknowledged": all(effect.acknowledged for effect in journal.effects)
        if journal
        else None,
        "provider_effects": "unknown",
        "provider_inspected": False,
        "safe_to_release": False,
    }
    if not service_testing_operation(operation):
        return view

    def refuse(reason: str) -> dict[str, object]:
        view["reason"] = reason
        return view

    if operation.status != "reconciliation_required":
        return refuse("recovery_operation_not_held")

    try:
        with store.testing_replacement_execution_lock(operation.operation_id) as check_lock:
            if check_lock is None:
                return refuse("recovery_execution_exclusion_unavailable")
            current = store.read_odoo_stable_target_replacement_operation_record(
                operation.operation_id
            )
            if current != operation:
                return refuse("recovery_operation_changed")
            assert current.authorization is not None
            if not launchplane_reconcile_authorization_allows(
                authorization=current.authorization,
                product=current.product,
                context=current.context,
                instances=("testing",),
                record_store=store,
            ):
                return refuse("recovery_authorization_changed")
            if journal is None:
                from control_plane.testing_legacy_replacement_inspection import (
                    inspect_legacy_replacement,
                )

                fingerprint = current_binding_fingerprint(store, current)
                legacy_inspection = inspect_legacy_replacement(
                    store, current, root, deadline_at=monotonic() + 15
                )
                check_lock()
                if (
                    store.read_odoo_stable_target_replacement_operation_record(
                        operation.operation_id
                    )
                    != current
                    or current_binding_fingerprint(store, current) != fingerprint
                ):
                    return refuse("recovery_operation_or_binding_changed")
                view["provider_inspected"] = legacy_inspection.provider_inspected
                if diagnostics is not None:
                    diagnostics.append(legacy_inspection.description)
                return refuse("recovery_journal_absent")
            if not view["attempt_matches"]:
                return refuse("recovery_attempt_changed")
            if source_exceeds_current_capacity(journal):
                return refuse("recovery_source_exceeds_bound")
            view["binding_matches"] = (
                current_binding_fingerprint(store, current) == journal.target_fingerprint
            )
            if not view["binding_matches"]:
                return refuse("recovery_binding_changed")
            if not all(_outcome_provable(effect) for effect in journal.effects):
                if diagnostics is not None:
                    diagnostics.append(_unproven_effect_paths(journal))
                return refuse("recovery_dispatch_unacknowledged")
            if any(
                effect.path
                not in _SYNCHRONOUS_PATHS
                | {"/api/compose.deploy", "/api/compose.redeploy", "/api/schedule.runManually"}
                for effect in journal.effects
            ):
                return refuse("recovery_effect_unsupported")
            if _now() < current.updated_at:
                return refuse("recovery_inspection_before_fence")
            inspection = inspect_testing_replacement(current, root, deadline_at=monotonic() + 15)
            if inspection is None:
                return refuse("recovery_provider_evidence_incomplete")
            view["provider_inspected"] = True
            check_lock()
            if (
                store.read_odoo_stable_target_replacement_operation_record(operation.operation_id)
                != current
                or current_binding_fingerprint(store, current) != journal.target_fingerprint
            ):
                view.update(
                    journal="unknown",
                    attempt_matches=None,
                    binding_matches=None,
                    effects_acknowledged=None,
                )
                return refuse("recovery_operation_or_binding_changed")
            view.update(status="eligible", reason="", provider_effects="quiescent_observed")
            # Eligibility is a read-time observation, never a cancellation attestation.
            return view
    except Exception as error:
        view.update(attempt_matches=None, binding_matches=None, effects_acknowledged=None)
        logging.getLogger(__name__).info(
            "Testing recovery read unavailable for %s (%s)",
            operation.operation_id,
            type(error).__name__,
        )
        return refuse("recovery_evidence_unavailable")


def recover_stranded_testing_replacements(
    store: TestingRecoveryStore, root: Path
) -> tuple[str, ...]:
    recovered = []
    for operation in store.list_odoo_stable_target_replacement_operation_records(
        instance_name="testing",
        statuses=("reconciliation_required",),
        limit=10,
    ):
        if not service_testing_operation(operation):
            continue
        if operation.recovery_journal is not None and source_exceeds_current_capacity(
            operation.recovery_journal
        ):
            continue
        try:
            # Rebuilding is a new resource generation, not historical-effect proof.
            # The store excludes the old executor and rechecks safety atomically.
            if store.supersede_disposable_testing_replacement(operation):
                recovered.append(operation.operation_id)
                store.request_product_reconcile(
                    ProductReconcileTarget(product=operation.product, target_kind="testing"),
                    requested_at=_now(),
                )
                continue
            with store.testing_replacement_execution_lock(operation.operation_id) as check_lock:
                if check_lock is None:
                    continue
                current = store.read_odoo_stable_target_replacement_operation_record(
                    operation.operation_id
                )
                if current != operation or current.recovery_journal is None:
                    continue
                retained_generation = getattr(store, "read_retained_testing_generation", None)
                if (
                    callable(retained_generation)
                    and retained_generation(operation.operation_id) is not None
                ):
                    # Check under executor exclusion: retirement may have committed
                    # after the sweep read. Only an isolated successor supersedes it.
                    continue
                authorization = current.authorization
                assert authorization is not None
                if not launchplane_reconcile_authorization_allows(
                    authorization=authorization,
                    product=current.product,
                    context=current.context,
                    instances=("testing",),
                    record_store=store,
                ):
                    continue
                if (
                    current_binding_fingerprint(store, current)
                    != current.recovery_journal.target_fingerprint
                ):
                    continue
                inspected_at = _now()
                if inspected_at < current.updated_at:
                    continue
                inspection = inspect_testing_replacement(current, root)
                if inspection is None:
                    continue
                check_lock()
                evidence_digest = recovery_binding_fingerprint([inspection])
                cancellation = DurableOperationCancellation(
                    reason="Launchplane proved its testing effects quiescent; the bounded reconciler may retry.",
                    cancelled_at=_now(),
                    caller=authorization.caller,
                    reconciliation_attestation=DurableOperationReconciliationAttestation(
                        provider_inspected_at=inspected_at,
                        provider_state=inspection["state"],
                        evidence_reference=f"operation:{current.operation_id}:recovery:{evidence_digest}",
                        safe_to_release=True,
                    ),
                )
                cancelled = current.model_copy(
                    update={
                        "status": "cancelled",
                        "phase": "cancelled",
                        "updated_at": cancellation.cancelled_at,
                        "finished_at": cancellation.cancelled_at,
                        "error_code": "",
                        "error_message": "",
                        "cancellation": cancellation,
                        "recovery_journal": current.recovery_journal.model_copy(
                            update={
                                "inspection": {**current.recovery_journal.inspection, **inspection}
                            }
                        ),
                    }
                )
                if store.cancel_pending_odoo_stable_target_replacement_operation_record(
                    cancelled, expected_record=current
                ):
                    recovered.append(current.operation_id)
                    store.request_product_reconcile(
                        ProductReconcileTarget(product=current.product, target_kind="testing"),
                        requested_at=_now(),
                    )
        except Exception:
            # Provider, storage, or authority uncertainty never releases the fence.
            logging.exception(
                "Testing replacement recovery could not prove safety for %s", operation.operation_id
            )
    return tuple(recovered)
