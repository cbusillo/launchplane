from __future__ import annotations

import base64
import hashlib
import json
from typing import Any, NamedTuple

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from control_plane.contracts.guest_capture_credential import (
    GUEST_CAPTURE_BINDING_PREFIX,
    GuestCaptureBoundary,
    GuestCaptureCredential,
)
from control_plane.contracts.product_profile_record import LaunchplaneProductProfileRecord
from control_plane.contracts.production_backup_gate import ProductionBackupGateRequest
from control_plane.contracts.secret_record import SecretAuditEvent, SecretBinding, SecretRecord
from control_plane.guest_capture_credentials import (
    CAPTURE_KEYS,
    capture_boundary,
    is_same_guest,
    lane_capture_pins,
    plan_guest_capture_credential,
    validate_guest_capture_enrollment,
)
from control_plane.product_config import _plan_product_config_secret_write
from control_plane.production_backup_credentials import BackupCredentialBindingRequest
from control_plane.secrets import (
    LAUNCHPLANE_WORKER_SECRET_INTEGRATION,
    _audit_event_id,
    expected_secret_id,
)
from control_plane.storage.postgres import PostgresRecordStore
from control_plane.storage.product_authority_bundle import ProductAuthorityBundle
from control_plane.workflows.production_backup_gate import resolve_production_backup_binding
from control_plane.workflows.ship import utc_now_timestamp

GENERATION_SOURCE = "service:capture-key-generation"


class RetiringCapturePair(NamedTuple):
    records: tuple[SecretRecord, ...] = ()
    bindings: tuple[SecretBinding, ...] = ()
    pins: tuple[GuestCaptureCredential, ...] = ()


class CaptureKeyGenerationPlan(NamedTuple):
    review: dict[str, object]
    boundary: GuestCaptureBoundary
    retiring: RetiringCapturePair


BOUNDARY_NAME_DIGITS = 8


def generated_capture_key_name(key: str, boundary: GuestCaptureBoundary) -> str:
    digest = boundary.event_id.removeprefix(GUEST_CAPTURE_BINDING_PREFIX)[:BOUNDARY_NAME_DIGITS]
    return f"{key}_{boundary.guest_kind.upper()}{boundary.guest_id}_{digest.upper()}"


def unused_capture_pairs(
    boundary: GuestCaptureBoundary,
    records: tuple[SecretRecord, ...],
    bindings: tuple[SecretBinding, ...],
    capture_state: dict[str, list[dict[str, Any]]],
) -> RetiringCapturePair:
    configured = tuple(
        binding
        for binding in bindings
        if binding.binding_key in CAPTURE_KEYS and binding.status == "configured"
    )
    configured_ids = frozenset(binding.secret_id for binding in configured)
    pins = tuple(pin for pin in lane_capture_pins(capture_state) if pin.secret_ids & configured_ids)
    if not configured_ids <= frozenset().union(*(pin.secret_ids for pin in pins)):
        raise ValueError("Pin the lane's existing capture credentials before replacing them.")
    if any(pin.boundary != boundary and is_same_guest(pin.boundary, boundary) for pin in pins):
        raise ValueError("Only the capture endpoint changed; rebind the existing pair.")
    in_use = {
        GuestCaptureBoundary.model_validate(value)
        for value in capture_state["pinned_boundaries_in_use"]
    }
    kept = frozenset().union(*(pin.secret_ids for pin in pins if pin.boundary in in_use))
    retired_pins = tuple(pin for pin in pins if not pin.secret_ids & kept)
    retiring_ids = configured_ids & frozenset().union(*(pin.secret_ids for pin in retired_pins))
    retiring_records = tuple(record for record in records if record.secret_id in retiring_ids)
    if len(retiring_records) != len(retiring_ids):
        raise ValueError("The lane's capture credentials are unavailable or changed.")
    return RetiringCapturePair(
        retiring_records,
        tuple(binding for binding in configured if binding.secret_id in retiring_ids),
        retired_pins,
    )


def plan_capture_key_generation(
    store: PostgresRecordStore,
    profile: LaunchplaneProductProfileRecord,
    context: str,
    instance: str,
    records: tuple[SecretRecord, ...],
    bindings: tuple[SecretBinding, ...],
    request: BackupCredentialBindingRequest,
    capture_state: dict[str, list[dict[str, Any]]],
) -> CaptureKeyGenerationPlan:
    worker = resolve_production_backup_binding(
        store,
        ProductionBackupGateRequest(
            product=profile.product,
            context=context,
            instance=instance,
            promotion_action=request.promotion_action,
            backup_record_id="key-enrollment-only",
        ),
    )
    boundary = capture_boundary(worker.policy, worker.source_target, worker.destination_target)
    lines = request.known_hosts.strip().splitlines()
    if len(lines) != 1:
        raise ValueError("Supply one independently verified public host key.")
    fields = lines[0].split()
    if len(fields) != 3 or fields[0] != boundary.host:
        raise ValueError("Host verification must name only the approved capture endpoint.")
    serialization.load_ssh_public_key(" ".join(fields[1:]).encode())
    names = {generated_capture_key_name(key, boundary) for key in CAPTURE_KEYS}
    if any(record.name in names and record.status == "configured" for record in records):
        raise ValueError("A capture key was already generated for this guest.")
    retiring = unused_capture_pairs(boundary, records, bindings, capture_state)
    private_key_secret_id, known_hosts_secret_id = (
        expected_secret_id(
            integration=LAUNCHPLANE_WORKER_SECRET_INTEGRATION,
            name=generated_capture_key_name(key, boundary),
            context=context,
            instance=instance,
        )
        for key in CAPTURE_KEYS
    )
    candidate = GuestCaptureCredential(
        boundary=boundary,
        custody_context=context,
        custody_instance=instance,
        private_key_secret_id=private_key_secret_id,
        known_hosts_secret_id=known_hosts_secret_id,
    )
    validate_guest_capture_enrollment(candidate, capture_state)
    digest = hashlib.sha256(
        json.dumps(
            {
                "profile": profile.model_dump(mode="json"),
                "records": sorted(
                    (record.model_dump(mode="json") for record in records),
                    key=lambda item: item["secret_id"],
                ),
                "bindings": sorted(
                    (binding.model_dump(mode="json") for binding in bindings),
                    key=lambda item: item["binding_id"],
                ),
                "capture_state": capture_state,
                "request": request.model_dump(exclude={"mode", "reviewed_plan_sha256"}),
                "worker": worker.model_dump(mode="json"),
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()
    review: dict[str, object] = {
        "plan_sha256": digest,
        "changed": True,
        "boundary_binding_id": boundary.event_id,
        "product": profile.product,
        "context": context,
        "instance": instance,
        "capture_started": False,
        "retired_capture_keys": generated_capture_keys(store, retiring.records),
        "retired_credentials": [record.name for record in retiring.records],
        "retired_guest_boundaries": [
            pin.boundary.model_dump(mode="json", include={"host", "guest_kind", "guest_id"})
            for pin in retiring.pins
        ],
    }
    return CaptureKeyGenerationPlan(review, boundary, retiring)


def generate_capture_key_bundle(
    store: PostgresRecordStore,
    *,
    context: str,
    instance: str,
    boundary: GuestCaptureBoundary,
    known_hosts: str,
    actor: str,
    retiring: RetiringCapturePair,
) -> tuple[ProductAuthorityBundle, GuestCaptureCredential, dict[str, str]]:
    private = Ed25519PrivateKey.generate()
    public = (
        private.public_key()
        .public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
        .decode("ascii")
    )
    fingerprint = "SHA256:" + base64.b64encode(
        hashlib.sha256(base64.b64decode(public.split()[1])).digest()
    ).decode("ascii").rstrip("=")
    plans = [
        _plan_product_config_secret_write(
            record_store=store,
            scope="context_instance",
            integration=LAUNCHPLANE_WORKER_SECRET_INTEGRATION,
            name=generated_capture_key_name(key, boundary),
            binding_key=key,
            plaintext_value=value,
            context_name=context,
            instance_name=instance,
            actor=actor,
            source_label=GENERATION_SOURCE,
            value_source="generated",
        )
        for key, value in zip(
            CAPTURE_KEYS,
            (
                private.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.OpenSSH,
                    serialization.NoEncryption(),
                ).decode("ascii"),
                known_hosts.strip() + "\n",
            ),
            strict=True,
        )
    ]
    created = ProductAuthorityBundle(
        secret_records=tuple(record for plan in plans for record in plan["secret_records"]),
        secret_versions=tuple(version for plan in plans for version in plan["secret_versions"]),
        secret_bindings=tuple(binding for plan in plans for binding in plan["secret_bindings"]),
        secret_audit_events=tuple(event for plan in plans for event in plan["secret_audit_events"]),
        absent_secret_ids=tuple(
            str(plan["secret_id"]) for plan in plans if plan["action"] == "created"
        ),
    )
    enrollment = plan_guest_capture_credential(
        boundary, created.secret_records, created.secret_bindings, context, instance
    )
    retirement = retirement_writes(retiring, actor=actor, replaced_by=boundary)
    bundle = created.model_copy(
        update={field: (*getattr(created, field), *rows) for field, rows in retirement.items()}
    )
    public_metadata = {
        "public_key": public,
        "fingerprint": fingerprint,
        "boundary_binding_id": boundary.event_id,
        "private_key_binding": created.secret_bindings[0].binding_id,
        "known_hosts_binding": created.secret_bindings[1].binding_id,
    }
    created.secret_audit_events[0].metadata.update(
        {
            **public_metadata,
            "version_id": created.secret_records[0].current_version_id,
        }
    )
    return bundle, enrollment, public_metadata


def retirement_writes(
    retiring: RetiringCapturePair,
    *,
    actor: str,
    replaced_by: GuestCaptureBoundary,
) -> dict[str, tuple[Any, ...]]:
    now = utc_now_timestamp()
    return {
        "secret_records": tuple(
            record.model_copy(update={"status": "disabled", "updated_at": now, "updated_by": actor})
            for record in retiring.records
        ),
        "secret_bindings": tuple(
            binding.model_copy(update={"status": "disabled", "updated_at": now})
            for binding in retiring.bindings
        ),
        "secret_audit_events": tuple(
            SecretAuditEvent(
                event_id=_audit_event_id(secret_id=binding.secret_id, event_type="disabled"),
                secret_id=binding.secret_id,
                event_type="disabled",
                recorded_at=now,
                actor=actor,
                detail="Launchplane retired a capture key replaced for a new guest.",
                metadata={
                    "source": GENERATION_SOURCE,
                    "binding_key": binding.binding_key,
                    "replaced_by_boundary_binding_id": replaced_by.event_id,
                },
            )
            for binding in retiring.bindings
        ),
    }


def generated_capture_keys(
    store: PostgresRecordStore, records: tuple[SecretRecord, ...]
) -> list[dict[str, str]]:
    result = []
    for record in records:
        if record.status != "configured":
            continue
        for event in store.list_secret_audit_events(secret_id=record.secret_id):
            if (
                event.metadata.get("source") != GENERATION_SOURCE
                or event.metadata.get("version_id") != record.current_version_id
            ):
                continue
            result.append(
                {
                    key: event.metadata[key]
                    for key in (
                        "public_key",
                        "fingerprint",
                        "boundary_binding_id",
                        "private_key_binding",
                        "known_hosts_binding",
                    )
                }
            )
    return result
