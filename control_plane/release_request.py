import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from control_plane.contracts.product_profile_record import LaunchplaneProductProfileRecord
from control_plane.contracts.release_request import (
    ReleaseRequestDecisionRecord,
    ReleaseRequestSource,
)
from control_plane.contracts.release_review import ReleaseReviewStatus, InitialVersionTestNotes
from control_plane.generic_web_release_settings import requires_initial_settings_request
from control_plane.release_invitation import (
    _accepted_release_in_progress,
    _client_release_requests_enabled,
    prelaunch_odoo_first_release,
    _last_client_decision,
    _ready,
    publish_release_invitation,
)
from control_plane.release_review import ReleaseReviewStore, current_release_review
from control_plane.storage.postgres import ProductProfileCompareWriteResult


def release_request_id(
    profile: LaunchplaneProductProfileRecord,
    checklist_digest: str,
    client_decision_record_id: str,
) -> str:
    return hashlib.sha256(
        json.dumps(
            (
                profile.product,
                profile.repository,
                profile.owner.github_id,
                checklist_digest,
                client_decision_record_id,
            ),
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def record_release_request(
    *,
    store: ReleaseReviewStore,
    profile: LaunchplaneProductProfileRecord,
    review: ReleaseReviewStatus,
    source: ReleaseRequestSource,
    reason: str,
    decision_reference: str,
    actor: str,
    initial_version_test_notes: str = "",
    control_plane_root: Path | None = None,
) -> LaunchplaneProductProfileRecord:
    from control_plane.client_release import live_temporary_hotfix

    initial_notes = None
    if initial_version_test_notes:
        from control_plane.initial_version_review import (
            initial_version_inputs_sha256,
        )

        if (
            review.checklist is None
            or review.checklist.initial_version is None
            or control_plane_root is None
        ):
            raise ValueError("The initial review checklist is unavailable.")
        initial_notes = InitialVersionTestNotes(
            inputs_sha256=initial_version_inputs_sha256(review.checklist),
            client_test_notes=initial_version_test_notes.strip(),
        )
        review = current_release_review(
            record_store=store,
            profile=profile,
            control_plane_root=control_plane_root,
            initial_version_test_notes=initial_notes,
            include_prelaunch=prelaunch_odoo_first_release(profile),
        )
        if (
            review.checklist is None
            or review.checklist.initial_version is None
            or initial_version_inputs_sha256(review.checklist) != initial_notes.inputs_sha256
        ):
            raise ValueError("The initial version changed while its notes were prepared.")
    elif (
        profile.release_request is not None
        and review.checklist is not None
        and review.checklist.initial_version is not None
    ):
        initial_notes = profile.release_request.initial_version_review
    standing_request = profile.release_on_acceptance == "director_standing" and (
        profile.production_use == "prelaunch"
        or review.checklist is not None
        and (
            review.checklist.initial_version is not None
            or requires_initial_settings_request(
                review.checklist.production, review.checklist.candidate
            )
        )
    )
    if not _client_release_requests_enabled(profile, include_director_standing=standing_request):
        raise ValueError("This product does not request Client releases.")
    if not _ready(review, profile, standing=standing_request):
        raise ValueError("The release is not ready for a Client request.")
    assert review.checklist is not None
    with store.release_review_publication_lock(record_id=f"invitation:{profile.product}"):
        if store.read_product_profile_record(profile.product) != profile:
            raise ValueError("The product changed before the release request was recorded.")
        if live_temporary_hotfix(store, profile) is not None:
            raise ValueError("The temporary hotfix awaits the Client's review first.")
        client_decision = _last_client_decision(store, profile)
        if _accepted_release_in_progress(
            store, profile, client_decision, review.checklist.production, review.checklist.candidate
        ):
            raise ValueError("An accepted release is still in progress.")
        client_decision_id = client_decision.record_id if client_decision else ""
        record_id = release_request_id(profile, review.checklist_digest, client_decision_id)
        if profile.release_request is not None and profile.release_request.record_id == record_id:
            return profile
        now = datetime.now(UTC).isoformat()
        request = ReleaseRequestDecisionRecord(
            record_id=record_id,
            product=profile.product,
            repository=profile.repository,
            owner_github_id=profile.owner.github_id,
            checklist_digest=review.checklist_digest,
            production=review.checklist.production,
            candidate=review.checklist.candidate,
            initial_version_review=initial_notes,
            client_decision_record_id=client_decision_id,
            source=source,
            reason=reason,
            decision_reference=decision_reference,
            actor=actor,
            decided_at=now,
        )
        replacement = profile.model_copy(update={"release_request": request, "updated_at": now})
        result = store.compare_and_write_product_profile_record(
            expected_record=profile, replacement_record=replacement
        )
        if result is not None and (
            not isinstance(result, ProductProfileCompareWriteResult) or result.status != "written"
        ):
            raise ValueError("The product changed before the release request was recorded.")
        return replacement


def request_release_review(
    *,
    store: ReleaseReviewStore,
    profile: LaunchplaneProductProfileRecord,
    review: ReleaseReviewStatus,
    control_plane_root: Path,
    source: ReleaseRequestSource,
    reason: str,
    decision_reference: str,
    actor: str,
    initial_version_test_notes: str = "",
) -> bool:
    saved = record_release_request(
        store=store,
        profile=profile,
        review=review,
        source=source,
        reason=reason,
        decision_reference=decision_reference,
        actor=actor,
        initial_version_test_notes=initial_version_test_notes,
        control_plane_root=control_plane_root,
    )
    if saved.release_on_acceptance == "director_standing":
        return True
    return publish_release_invitation(
        store=store,
        profile=saved,
        control_plane_root=control_plane_root,
        send_reminder=False,
    )
