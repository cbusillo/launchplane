"""Compile and evaluate release review from current Launchplane lane records."""

import hashlib
from datetime import datetime
from contextlib import AbstractContextManager, ExitStack
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple, Protocol, cast, Literal, overload
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote

import click

from control_plane.generic_web_release_settings import (
    desired_release_settings,
    recorded_release_settings,
    ReleaseSettingsStore,
)
from control_plane.client_test_notes import change_client_review, owner_test_notes
from control_plane.contracts.artifact_identity import ArtifactIdentityManifest
from control_plane.contracts.odoo_instance_override_record import OdooInstanceOverrideRecord
from control_plane.contracts.odoo_website_settings import OdooWebsiteSettingsIntent
from control_plane.contracts.environment_inventory import EnvironmentInventory
from control_plane.contracts.deployment_record import DeploymentRecord
from control_plane.generic_web_source_qualification import (
    GenericWebSourceQualificationStore,
    GenericWebSourceUnqualified,
    GenericWebSourceOperationUnresolved,
    recorded_generic_web_source_inventory,
    qualified_generic_web_source_inventory,
)
from control_plane.contracts.product_profile_record import LaunchplaneProductProfileRecord
from control_plane.contracts.product_review import ProductReviewDecisionRecord
from control_plane.contracts.preview_record import PreviewRecord
from control_plane.contracts.release_review import (
    ReleaseChecklist,
    ReleaseEvidenceReason,
    ReleaseReviewDecisionRecord,
    ReleaseReviewStatus,
    ReleaseReviewItem,
    InitialVersionTestNotes,
    ReleaseVersion,
    AbsentProduction,
)
from control_plane.contracts.release_tuple_record import ReleaseTupleRecord
from control_plane.release_review_github import (
    GitHubRead,
    pull_requests_missing_owner_test_notes,
    recorded_preview_hosts,
    read_release_changes,
)
from control_plane.release_review_shared import read_shared_source_changes
from control_plane.artifact_release_inputs import repository_key
from control_plane.odoo_website_settings import matches_production_origin
from control_plane.release_compatibility import classify_release_database_compatibility
from control_plane.workflows.launchplane import (
    github_api_request,
    resolve_launchplane_github_token,
    launchplane_github_token,
)
from control_plane.contracts.canonical_json import nonvalidating_compact_sorted_json_sha256


class ReleaseReviewStore(GenericWebSourceQualificationStore, ReleaseSettingsStore, Protocol):
    def list_preview_records(
        self,
        *,
        context_name: str = "",
        anchor_repo: str = "",
        anchor_pr_number: int | None = None,
        limit: int | None = None,
    ) -> tuple[PreviewRecord, ...]: ...

    def release_review_publication_lock(
        self, *, record_id: str
    ) -> AbstractContextManager[None]: ...

    def read_product_profile_record(self, product: str) -> LaunchplaneProductProfileRecord: ...

    def compare_and_write_product_profile_record(
        self,
        *,
        expected_record: LaunchplaneProductProfileRecord,
        replacement_record: LaunchplaneProductProfileRecord,
    ) -> object: ...

    def read_release_tuple_record(
        self, *, context_name: str, channel_name: str
    ) -> ReleaseTupleRecord: ...

    def read_artifact_manifest(self, artifact_id: str) -> ArtifactIdentityManifest: ...

    def read_environment_inventory(
        self, *, context_name: str, instance_name: str
    ) -> EnvironmentInventory: ...

    def read_deployment_record(self, record_id: str) -> DeploymentRecord: ...

    def list_product_review_decision_records(
        self, *, repository: str, pull_request_number: int, limit: int | None = None
    ) -> tuple[ProductReviewDecisionRecord, ...]: ...

    def create_release_review_decision_record_if_absent(
        self, record: ReleaseReviewDecisionRecord
    ) -> ReleaseReviewDecisionRecord: ...

    def record_release_review_decision_publication(
        self, *, record_id: str, release_issue_url: str
    ) -> ReleaseReviewDecisionRecord: ...

    def list_release_review_decision_records(
        self, *, product: str, limit: int | None = None
    ) -> tuple[ReleaseReviewDecisionRecord, ...]: ...

    def read_release_review_decision_record(
        self, *, product: str, record_id: str
    ) -> ReleaseReviewDecisionRecord: ...


RELEASE_RECORD_PENDING = (
    "The decision is saved, but the release record could not be published. Try recording it again."
)
CLIENT_APPROVAL_REQUIRED = "Client approval of this release is required."

RELEASE_EVIDENCE_MESSAGES: dict[ReleaseEvidenceReason, str] = {
    "testing_lane_missing": "This product has no testing lane to release from.",
    "source_control_access_unavailable": "Launchplane cannot read this product's source control.",
    "production_identity_missing": "Production has no recorded deployed version.",
    "candidate_identity_missing": "Testing has no qualified deployed version.",
    "production_settings_unavailable": "Production release settings could not be verified.",
    "candidate_operation_unresolved": "Testing has an unresolved operation. Fresh release work waits until it finishes.",
    "release_record_missing": "A release record Launchplane needs is missing.",
    "github_read_failed": "Reading this release's changes from GitHub failed. Reload to try again.",
}

_LOGGER = logging.getLogger(__name__)


def _read_release_github(*, path: str, token: str, product: str, trace_id: str) -> object:
    """Retry one transient checklist GET, never a release decision or provider write."""
    for attempt in (1, 2):
        try:
            return github_api_request(path=path, token=token)
        except click.ClickException as error:
            cause = error.__cause__
            status = cause.code if isinstance(cause, HTTPError) else None
            transient = (
                status in {408, 500, 502, 503, 504}
                if isinstance(cause, HTTPError)
                else isinstance(cause, (URLError, OSError, json.JSONDecodeError))
            )
            retry = attempt == 1 and transient
            # Paths are locally compiled API routes. Drop queries and all provider text,
            # which can contain private URLs, headers, or response bodies.
            _LOGGER.warning(
                "release checklist GitHub read failed product=%s path=%s trace_id=%s "
                "attempt=%d status=%s error_type=%s retry=%s",
                product,
                path.split("?", 1)[0],
                trace_id or "-",
                attempt,
                status or "-",
                type(cause or error).__name__,
                retry,
            )
            if not retry:
                raise
    raise AssertionError("Checklist read attempts exhausted without a result.")


class PullRequestNotes(NamedTuple):
    title: str
    client_test_notes: str
    client_test_notes_error: str
    head_sha: str = ""
    state: str = ""
    latest_client_comment: str = ""
    latest_client_comment_url: str = ""


UNREAD_PULL_REQUEST_NOTES = PullRequestNotes(
    title="",
    client_test_notes="",
    client_test_notes_error="The test notes could not be loaded. Refresh the review.",
)


def read_pull_request_notes(
    *,
    control_plane_root: Path,
    profile: LaunchplaneProductProfileRecord,
    pull_request_number: int,
    trace_id: str,
    include_client_comment: bool = True,
) -> PullRequestNotes:
    path = f"/repos/{quote(profile.repository)}/pulls/{pull_request_number}"
    try:
        with launchplane_github_token(
            token_resolver=resolve_launchplane_github_token,
            api_request=github_api_request,
            control_plane_root=control_plane_root,
            context_name=profile.preview.context,
            repository=profile.repository,
        ) as token:
            latest_comment = ""
            latest_comment_url = ""
            pull = (
                _read_release_github(
                    path=path, token=token, product=profile.product, trace_id=trace_id
                )
                if token
                else None
            )
            if include_client_comment and token and profile.owner.is_set:
                try:
                    for page in range(1, 11):
                        comments = _read_release_github(
                            path=f"/repos/{quote(profile.repository)}/issues/{pull_request_number}/comments?per_page=100&page={page}",
                            token=token,
                            product=profile.product,
                            trace_id=trace_id,
                        )
                        if not isinstance(comments, list):
                            raise ValueError("Client comment history is unavailable.")
                        for comment in comments:
                            if not isinstance(comment, dict):
                                continue
                            author = comment.get("user")
                            if isinstance(author, dict) and author.get("id") == int(
                                profile.owner.github_id
                            ):
                                body = comment.get("body")
                                url = comment.get("html_url")
                                latest_comment = body if isinstance(body, str) else ""
                                latest_comment_url = url if isinstance(url, str) else ""
                        if len(comments) < 100:
                            break
                    else:
                        raise ValueError("Client comment history is incomplete.")
                except (click.ClickException, OSError, ValueError):
                    latest_comment = ""
                    latest_comment_url = ""
                    _LOGGER.warning("Client comment could not be read.", exc_info=True)
    except (click.ClickException, OSError, ValueError) as error:
        _LOGGER.warning(
            "product review pull request read failed product=%s trace_id=%s error_type=%s",
            profile.product,
            trace_id or "-",
            type(error).__name__,
        )
        return UNREAD_PULL_REQUEST_NOTES
    if not isinstance(pull, dict) or not isinstance(pull.get("title"), str):
        return UNREAD_PULL_REQUEST_NOTES
    labels = pull.get("labels", [])
    if not isinstance(labels, list) or any(
        not isinstance(label, dict) or not isinstance(label.get("name"), str) for label in labels
    ):
        return UNREAD_PULL_REQUEST_NOTES
    body = str(pull.get("body") or "")
    intent = change_client_review(
        body=body,
        labels=tuple(label["name"] for label in labels),
        review_label=profile.owner.review_label,
    )
    head = pull.get("head")
    head_sha = head.get("sha") if isinstance(head, dict) else None
    state = pull.get("state")
    return PullRequestNotes(
        title=pull["title"],
        latest_client_comment=latest_comment,
        latest_client_comment_url=latest_comment_url,
        client_test_notes=owner_test_notes(body),
        client_test_notes_error=intent.error,
        head_sha=head_sha.lower()
        if isinstance(head_sha, str) and re.fullmatch(r"[0-9a-fA-F]{40}", head_sha)
        else "",
        state=state if isinstance(state, str) and state in {"open", "closed"} else "",
    )


@dataclass(eq=False)
class ReleaseEvidenceUnavailable(ValueError):
    """The release checklist cannot be compiled, for one fixed, public-safe reason."""

    code: ReleaseEvidenceReason

    def __post_init__(self) -> None:
        super().__init__(RELEASE_EVIDENCE_MESSAGES[self.code])


def _identity_missing(instance: str) -> ReleaseEvidenceUnavailable:
    return ReleaseEvidenceUnavailable(
        "production_identity_missing" if instance == "prod" else "candidate_identity_missing"
    )


def checklist_digest(checklist: ReleaseChecklist) -> str:
    payload = checklist.model_dump(mode="json")
    # Derived engineering evidence is bound to the immutable artifact pair,
    # not an additional Client decision. Preserve existing exact-tuple acceptance.
    payload.pop("database_compatibility", None)
    # Prior preview decisions are helpful annotations, never release approval.
    for item in payload["items"]:
        item.pop("already_reviewed")
        item.pop("client_test_notes_error", None)
    for source in payload.get("shared_sources", ()):
        for item in source["items"]:
            item.pop("already_reviewed")
            item.pop("client_test_notes_error", None)
    return nonvalidating_compact_sorted_json_sha256(payload)


def release_website_settings(
    *,
    store: object,
    profile: LaunchplaneProductProfileRecord,
    artifact_id: str,
    instance: str,
) -> OdooWebsiteSettingsIntent | None:
    prod = next((lane for lane in profile.lanes if lane.instance == "prod"), None)
    reader = getattr(store, "read_odoo_instance_override_record", None)
    if profile.driver_id != "odoo" or prod is None or not callable(reader):
        return None
    try:
        record: OdooInstanceOverrideRecord = reader(context_name=prod.context, instance_name="prod")
    except FileNotFoundError:
        return None
    if instance == "prod" and not record.last_apply.website_settings_verified:
        return None
    settings = record.last_apply.website_settings if instance == "prod" else record.website_settings
    if (
        instance != "prod"
        and settings is None
        and record.last_apply.website_settings_verified
        and record.last_apply.website_settings is not None
    ):
        # Withdrawal removes the pending change, not the verified baseline.
        # Review and re-apply that baseline explicitly for the new artifact.
        settings = record.last_apply.website_settings.model_copy(
            update={"artifact_id": artifact_id}
        )
    return (
        settings
        if settings is not None
        and settings.artifact_id == artifact_id
        and settings.settings.operation == "apply"
        else None
    )


@overload
def release_version(
    *,
    store: ReleaseReviewStore,
    profile: LaunchplaneProductProfileRecord,
    instance: Literal["testing"],
) -> ReleaseVersion: ...


@overload
def release_version(
    *, store: ReleaseReviewStore, profile: LaunchplaneProductProfileRecord, instance: str
) -> ReleaseVersion | AbsentProduction: ...


def release_version(
    *, store: ReleaseReviewStore, profile: LaunchplaneProductProfileRecord, instance: str
) -> ReleaseVersion | AbsentProduction:
    lane = next((lane for lane in profile.lanes if lane.instance == instance), None)
    if lane is None:
        if instance == "testing":
            raise ReleaseEvidenceUnavailable("testing_lane_missing")
        raise _identity_missing(instance)
    if profile.driver_id == "odoo":
        if instance == "prod":
            from control_plane.odoo_first_release import (
                first_release_is_stopped,
                first_release_production,
            )
            from control_plane.storage.postgres import PostgresRecordStore

            if isinstance(store, PostgresRecordStore):
                try:
                    if first_release_is_stopped(store, lane.context, product=profile.product):
                        return first_release_production(store, profile.product, lane.context)
                except (FileNotFoundError, ValueError, click.ClickException) as error:
                    raise ReleaseEvidenceUnavailable("production_settings_unavailable") from error
        try:
            release = store.read_release_tuple_record(
                context_name=lane.context, channel_name=instance
            )
        except FileNotFoundError as error:
            if instance == "prod":
                from control_plane.odoo_first_release import first_release_production
                from control_plane.storage.postgres import PostgresRecordStore

                if isinstance(store, PostgresRecordStore):
                    try:
                        return first_release_production(store, profile.product, lane.context)
                    except (FileNotFoundError, ValueError):
                        pass
            raise ReleaseEvidenceUnavailable("release_record_missing") from error
        try:
            artifact = store.read_artifact_manifest(release.artifact_id)
        except FileNotFoundError as error:
            raise ReleaseEvidenceUnavailable("release_record_missing") from error
        if release.context != lane.context or release.channel != instance:
            raise _identity_missing(instance)
        from control_plane.testing_serving_copy import require_published_testing_release

        try:
            require_published_testing_release(store, release)
        except (FileNotFoundError, ValueError) as error:
            raise _identity_missing(instance) from error
        return _odoo_release_version(store, profile, artifact, instance)
    try:
        inventory = (
            qualified_generic_web_source_inventory(store=store, profile=profile, lane=lane)
            if instance == "testing"
            else store.read_environment_inventory(context_name=lane.context, instance_name=instance)
        )
    except GenericWebSourceOperationUnresolved as error:
        raise ReleaseEvidenceUnavailable("candidate_operation_unresolved") from error
    except GenericWebSourceUnqualified as error:
        raise _identity_missing(instance) from error
    except FileNotFoundError as error:
        raise ReleaseEvidenceUnavailable("release_record_missing") from error
    return _generic_web_inventory_release_version(
        store=store, inventory=inventory, profile=profile, instance=instance, context=lane.context
    )


def _odoo_release_version(
    store: ReleaseReviewStore,
    profile: LaunchplaneProductProfileRecord,
    artifact: ArtifactIdentityManifest,
    instance: str,
) -> ReleaseVersion:
    sources = sorted(
        (repository_key(source.repository), source.ref)
        for source in artifact.addon_sources
        if repository_key(source.repository) != repository_key(profile.repository)
    )
    selectors = sorted(
        (repository_key(selector.repository), selector.selector, selector.resolved_ref)
        for selector in artifact.addon_selectors
        if repository_key(selector.repository) != repository_key(profile.repository)
    )
    shared_digest = hashlib.sha256(json.dumps([sources, selectors]).encode()).hexdigest()
    try:
        return ReleaseVersion(
            artifact_id=artifact.artifact_id,
            source_commit=artifact.source_commit,
            shared_addons_digest=shared_digest,
            website_settings_sha256=(
                settings.settings.digest
                if (
                    settings := release_website_settings(
                        store=store,
                        profile=profile,
                        artifact_id=artifact.artifact_id,
                        instance=instance,
                    )
                )
                else ""
            ),
        )
    except ValueError as error:
        raise _identity_missing(instance) from error


def recorded_generic_web_testing_version(
    *, store: ReleaseReviewStore, profile: LaunchplaneProductProfileRecord
) -> ReleaseVersion:
    lane = next((lane for lane in profile.lanes if lane.instance == "testing"), None)
    if lane is None:
        raise ReleaseEvidenceUnavailable("testing_lane_missing")
    try:
        inventory = recorded_generic_web_source_inventory(store=store, profile=profile, lane=lane)
    except GenericWebSourceUnqualified as error:
        raise _identity_missing("testing") from error
    return _generic_web_inventory_release_version(
        store=store, inventory=inventory, profile=profile, instance="testing", context=lane.context
    )


def _generic_web_inventory_release_version(
    *,
    store: ReleaseReviewStore,
    inventory: EnvironmentInventory,
    profile: LaunchplaneProductProfileRecord,
    instance: str,
    context: str,
) -> ReleaseVersion:
    identity = inventory.runtime_identity
    if (
        inventory.context != context
        or inventory.instance != instance
        or identity is None
        or inventory.deploy.status != "pass"
        or identity.product != profile.product
        or identity.instance != instance
    ):
        raise _identity_missing(instance)
    try:
        settings = None
        if instance == "testing":
            settings = desired_release_settings(store, profile)
        else:
            try:
                deployment = store.read_deployment_record(inventory.deployment_record_id)
            except FileNotFoundError:
                pass
            else:
                settings = recorded_release_settings(deployment)
    except (FileNotFoundError, ValueError, click.ClickException) as error:
        raise ReleaseEvidenceUnavailable("production_settings_unavailable") from error
    return ReleaseVersion(
        artifact_id=identity.artifact_id,
        source_commit=identity.source_git_ref,
        runtime_settings=settings,
    )


def build_release_review(
    *,
    store: ReleaseReviewStore,
    profile: LaunchplaneProductProfileRecord,
    read: GitHubRead,
    initial_version_test_notes: InitialVersionTestNotes | None = None,
    standing: bool = False,
) -> ReleaseReviewStatus:
    production = release_version(store=store, profile=profile, instance="prod")
    candidate = release_version(store=store, profile=profile, instance="testing")
    lane = next(lane for lane in profile.lanes if lane.instance == "testing")
    stale_settings = False
    settings_readback_failed = False
    prod_lane = next((lane for lane in profile.lanes if lane.instance == "prod"), None)
    reader = getattr(store, "read_odoo_instance_override_record", None)
    if profile.driver_id == "odoo" and prod_lane is not None and callable(reader):
        try:
            intent_record = reader(context_name=prod_lane.context, instance_name="prod")
            settings_readback_failed = bool(
                not intent_record.last_apply.website_settings_verified
                and (intent_record.website_settings or intent_record.last_apply.website_settings)
            )
            stale_settings = (
                intent_record.website_settings is not None
                and intent_record.website_settings.artifact_id != candidate.artifact_id
            )
        except FileNotFoundError:
            pass
    first_live_origin = ""
    if profile.driver_id == "odoo" and profile.production_use == "prelaunch" and not standing:
        from control_plane.odoo_website_indexing import production_origin

        first_live_origin = production_origin(store, profile)
    if production == candidate and not (
        stale_settings or settings_readback_failed or first_live_origin
    ):
        # The complete recorded identity already runs in production. There is
        # nothing to compare or accept; prior decisions/runs remain unchanged.
        checklist = ReleaseChecklist(
            product=profile.product,
            repository=profile.repository,
            owner_github_id=profile.owner.github_id,
            testing_url=lane.base_url,
            production=production,
            candidate=candidate,
            website_settings=release_website_settings(
                store=store, profile=profile, artifact_id=candidate.artifact_id, instance="testing"
            ),
            production_website_settings=release_website_settings(
                store=store, profile=profile, artifact_id=production.artifact_id, instance="prod"
            ),
            items=(),
        )
        return ReleaseReviewStatus(
            required=False,
            no_new_release=True,
            checklist_complete=True,
            checklist=checklist,
            checklist_digest=checklist_digest(checklist),
        )
    additional_changes: tuple[str, ...] = ()
    items: tuple[ReleaseReviewItem, ...]
    untracked: tuple[str, ...]
    initial_version = None
    try:
        # Preview drivers write bare repository anchors; readers accept both
        # bare and owner/repo. Keep both within the product's preview context.
        preview_hosts = recorded_preview_hosts(
            (
                record
                for anchor in (profile.repository, profile.repository.rsplit("/", 1)[-1])
                for record in store.list_preview_records(
                    context_name=profile.preview.context, anchor_repo=anchor
                )
            ),
            repository=profile.repository,
        )
        if isinstance(production, AbsentProduction):
            from control_plane.initial_version_review import initial_version_review

            try:
                initial_version, additional_changes = initial_version_review(
                    store, profile, store.read_artifact_manifest(candidate.artifact_id)
                )
            except (ValueError, click.ClickException) as error:
                raise ReleaseEvidenceUnavailable("production_settings_unavailable") from error
            items, untracked = (), ()
        else:
            items, untracked = read_release_changes(
                repository=profile.repository,
                production_commit=production.source_commit,
                candidate_commit=candidate.source_commit,
                read=read,
                preview_hosts=preview_hosts,
                review_label=profile.owner.review_label,
                policy_store=store,
            )
    except ReleaseEvidenceUnavailable:
        raise
    except (ValueError, click.ClickException) as error:
        raise ReleaseEvidenceUnavailable("github_read_failed") from error
    annotated = []
    for item in items:
        decisions = store.list_product_review_decision_records(
            repository=profile.repository, pull_request_number=item.pull_request_number
        )
        owner_decisions = [
            decision
            for decision in decisions
            if decision.product == profile.product
            and decision.owner_github_id == profile.owner.github_id
        ]
        latest = max(
            owner_decisions,
            key=lambda decision: (decision.decided_at, decision.record_id),
            default=None,
        )
        annotated.append(
            item.model_copy(
                update={
                    "already_reviewed": bool(
                        latest
                        and latest.decision == "accepted"
                        and latest.head_sha == item.head_sha
                    )
                }
            )
        )
    checklist = ReleaseChecklist(
        product=profile.product,
        repository=profile.repository,
        owner_github_id=profile.owner.github_id,
        testing_url=lane.base_url,
        production=production,
        candidate=candidate,
        items=tuple(annotated),
        untracked_commits=untracked,
        additional_changes=additional_changes,
        initial_version=initial_version,
        first_live_origin=first_live_origin,
        production_website_settings=release_website_settings(
            store=store, profile=profile, artifact_id=production.artifact_id, instance="prod"
        ),
        website_settings=release_website_settings(
            store=store, profile=profile, artifact_id=candidate.artifact_id, instance="testing"
        ),
        database_compatibility=(
            classify_release_database_compatibility(
                production=store.read_artifact_manifest(production.artifact_id),
                candidate=store.read_artifact_manifest(candidate.artifact_id),
            )
            if profile.driver_id == "odoo" and not isinstance(production, AbsentProduction)
            else None
        ),
    )
    if profile.driver_id == "odoo" and not isinstance(production, AbsentProduction):
        try:
            shared_sources, additional_changes = read_shared_source_changes(
                production=store.read_artifact_manifest(production.artifact_id),
                candidate=store.read_artifact_manifest(candidate.artifact_id),
                repository=profile.repository,
                read=read,
                preview_hosts=preview_hosts,
                review_label=profile.owner.review_label,
                policy_store=store,
                product_checklist=checklist,
            )
        except (ValueError, click.ClickException) as error:
            raise ReleaseEvidenceUnavailable("github_read_failed") from error
        checklist = checklist.model_copy(
            update={"shared_sources": shared_sources, "additional_changes": additional_changes}
        )
    if initial_version is not None:
        from control_plane.initial_version_review import recorded_initial_version_notes

        checklist = recorded_initial_version_notes(
            checklist,
            initial_version_test_notes
            or (
                profile.release_request.initial_version_review
                if profile.release_request is not None
                else None
            ),
        )
    elif initial_version_test_notes is not None:
        raise ValueError("Initial-version notes cannot prepare an ordinary release.")
    digest = checklist_digest(checklist)
    matching = [
        decision
        for decision in store.list_release_review_decision_records(product=profile.product)
        if decision.checklist_digest == digest
    ]
    latest_decision = max(
        matching, key=lambda decision: (decision.decided_at, decision.record_id), default=None
    )
    if (
        latest_decision
        and latest_decision.decision == "accepted"
        and not any(
            item.client_test_notes_error
            for item in (
                *latest_decision.checklist.items,
                *(
                    item
                    for source in latest_decision.checklist.shared_sources
                    for item in source.items
                ),
            )
        )
    ):
        # The digest binds the real notes and artifact pair, not this derived
        # validator annotation. Do not reinterpret an already-saved Client Accept.
        checklist = checklist.model_copy(
            update={
                "items": tuple(
                    item.model_copy(update={"client_test_notes_error": ""})
                    for item in checklist.items
                ),
                "shared_sources": tuple(
                    source.model_copy(
                        update={
                            "items": tuple(
                                item.model_copy(update={"client_test_notes_error": ""})
                                for item in source.items
                            )
                        }
                    )
                    for source in checklist.shared_sources
                ),
            }
        )
    blockers = checklist_blockers(checklist, profile=profile)
    approved = bool(latest_decision and latest_decision.release_issue_url) and (
        bool(latest_decision and latest_decision.decision == "overridden")
        # The Director's temporary hotfix approves its exact, complete checklist; the
        # Client reviews it afterwards (control_plane.client_release).
        or bool(
            not blockers
            and latest_decision
            and latest_decision.decision in ("accepted", "temporary_hotfix")
        )
    )
    if stale_settings:
        blockers += (
            "Website settings were prepared for an older testing build. Prepare them for the current artifact before release.",
        )
        approved = False
    if (
        checklist.website_settings is not None
        and prod_lane is not None
        and not matches_production_origin(store, prod_lane, checklist.website_settings)
    ):
        # A public-host change after preparation leaves the checklist digest
        # unchanged; refuse before any backup or deploy rather than in maintenance.
        blockers += (
            "Website settings name a public origin that production no longer resolves to. Prepare them again for the current origin; the Client then accepts the updated release.",
        )
        approved = False
    if settings_readback_failed:
        blockers += (
            "Website settings readback is unverified after a failed workflow. Retry the recorded maintenance/release before reviewing current settings.",
        )
        approved = False
    complete = not blockers
    if latest_decision and not latest_decision.release_issue_url:
        blockers += (RELEASE_RECORD_PENDING,)
    if not approved and not blockers:
        blockers = (
            "The Client requested changes." if latest_decision else CLIENT_APPROVAL_REQUIRED,
        )
    # Read the same durable train/preview evidence used by publication. Keeping
    # this derived avoids a stale failure record after an agent fixes the notes.
    # Import locally: the invitation evidence protocol extends ReleaseReviewStore.
    from control_plane.release_invitation_changes import (
        ReleaseInvitationNotesUnavailable,
        ReleaseInvitationProvenanceUnavailable,
        client_invitation_changes,
    )

    invitation_notes_error = ""
    if (
        profile.is_active
        and profile.production_use != "prelaunch"
        and profile.release_on_acceptance != "director_standing"
        and profile.owner.is_set
        and production != candidate
    ):
        try:
            client_invitation_changes(store, profile, checklist)
        except ReleaseInvitationNotesUnavailable as error:
            invitation_notes_error = str(error)
        except ReleaseInvitationProvenanceUnavailable:
            # Provenance fences invitation publication; this delivery-only read
            # must not turn that refusal into a missing release checklist.
            pass
    return ReleaseReviewStatus(
        required=not profile.prelaunch_bootstrap_authorized,
        approved=approved,
        checklist_complete=complete,
        checklist=checklist,
        checklist_digest=digest,
        blockers=() if approved else blockers,
        latest_decision=latest_decision,
        invitation_notes_error=invitation_notes_error,
    )


def checklist_blockers(
    checklist: ReleaseChecklist, *, profile: LaunchplaneProductProfileRecord
) -> tuple[str, ...]:
    blockers = []
    if not checklist.owner_github_id:
        blockers.append("No Client set for this product.")
    if not checklist.testing_url and profile.public_website != "none":
        blockers.append("The testing site URL is unavailable.")
    if (
        checklist.initial_version is not None
        and not checklist.initial_version.client_test_notes.strip()
    ):
        from control_plane.initial_version_review import INITIAL_TEST_NOTES_REQUIRED

        blockers.append(INITIAL_TEST_NOTES_REQUIRED)
    groups = [("", checklist.items, checklist.untracked_commits)] + [
        (f"{source.repository} ", source.items, source.untracked_commits)
        for source in checklist.shared_sources
    ]
    for repository, items, untracked in groups:
        for item in items:
            if not item.owner_test_notes.strip():
                blockers.append(
                    f"Pull request {repository}#{item.pull_request_number} has no Client test notes."
                )
            elif item.client_test_notes_error:
                blockers.append(
                    f"Pull request {repository}#{item.pull_request_number}: {item.client_test_notes_error}"
                )
            # A merge-train batch PR names each of its pull requests that came without notes.
            for number in pull_requests_missing_owner_test_notes(item.owner_test_notes):
                blockers.append(
                    f"Pull request {repository}#{number}, landed in {repository}#{item.pull_request_number},"
                    " has no Client test notes."
                )
        if untracked:
            blockers.append(
                f"The release contains {repository}commits without a merged pull request and Client test notes."
            )
    blockers.extend(checklist.additional_changes)
    return tuple(dict.fromkeys(blockers))


def unavailable_release_review(code: ReleaseEvidenceReason) -> ReleaseReviewStatus:
    return ReleaseReviewStatus(
        blockers=(
            f"The current release checklist is unavailable. {RELEASE_EVIDENCE_MESSAGES[code]}",
        ),
        unavailable_reason=code,
    )


def current_release_review(
    *,
    control_plane_root: Path,
    record_store: object,
    profile: LaunchplaneProductProfileRecord,
    include_prelaunch: bool = False,
    standing: bool = False,
    trace_id: str = "",
    initial_version_test_notes: InitialVersionTestNotes | None = None,
) -> ReleaseReviewStatus:
    with ExitStack() as credentials:
        if profile.prelaunch_bootstrap_authorized and not (include_prelaunch or standing):
            return ReleaseReviewStatus(required=False, approved=True)
        try:
            lane = next((lane for lane in profile.lanes if lane.instance == "testing"), None)
            if lane is None:
                raise ReleaseEvidenceUnavailable("testing_lane_missing")
            tokens: dict[str, str] = {}

            def read(path: str) -> object:
                # Each repository uses its existing scoped App access, including shared sources.
                parts = path.split("/")
                repository = unquote("/".join(parts[2:4]))
                if repository not in tokens:
                    tokens[repository] = credentials.enter_context(
                        launchplane_github_token(
                            token_resolver=resolve_launchplane_github_token,
                            api_request=github_api_request,
                            control_plane_root=control_plane_root,
                            context_name=lane.context,
                            repository=repository,
                        )
                    )
                if not tokens[repository]:
                    raise ReleaseEvidenceUnavailable("source_control_access_unavailable")
                return _read_release_github(
                    path=path, token=tokens[repository], product=profile.product, trace_id=trace_id
                )

            return build_release_review(
                store=cast(ReleaseReviewStore, record_store),
                profile=profile,
                read=read,
                initial_version_test_notes=initial_version_test_notes,
                standing=standing,
            )
        # Provider errors may contain private URLs: log and return only the fixed code.
        except ReleaseEvidenceUnavailable as error:
            return _unavailable(profile=profile, code=error.code, trace_id=trace_id, error=error)
        except click.ClickException as error:
            return _unavailable(
                profile=profile, code="github_read_failed", trace_id=trace_id, error=error
            )
        except (AttributeError, FileNotFoundError, ValueError) as error:
            return _unavailable(
                profile=profile, code="release_record_missing", trace_id=trace_id, error=error
            )


def _unavailable(
    *,
    profile: LaunchplaneProductProfileRecord,
    code: ReleaseEvidenceReason,
    trace_id: str,
    error: BaseException,
) -> ReleaseReviewStatus:
    _LOGGER.warning(
        "release checklist unavailable product=%s reason=%s trace_id=%s error_type=%s",
        profile.product,
        code,
        trace_id or "-",
        type(error.__cause__ or error).__name__,
    )
    return unavailable_release_review(code)


def require_release_approval(
    *,
    control_plane_root: Path,
    record_store: object,
    product: str,
    artifact_id: str = "",
    source_commit: str = "",
) -> ReleaseReviewDecisionRecord | None:
    profile = cast(ReleaseReviewStore, record_store).read_product_profile_record(product)
    review = current_release_review(
        control_plane_root=control_plane_root, record_store=record_store, profile=profile
    )
    if review.no_new_release:
        raise click.ClickException(
            "Production already runs the testing version; no new release to promote."
        )
    if not review.required:
        return None
    if not review.approved or review.checklist is None:
        raise click.ClickException(
            " ".join(review.blockers) or "Client release approval is required."
        )
    candidate = review.checklist.candidate
    if (artifact_id and artifact_id != candidate.artifact_id) or (
        source_commit and source_commit != candidate.source_commit
    ):
        raise click.ClickException("Promotion no longer matches the approved testing release.")
    return review.latest_decision


def _instant(value: str) -> datetime | None:
    """A timezone-aware instant, or None when the record cannot establish one."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def accepted_release_candidate(
    store: ReleaseReviewStore,
    profile: LaunchplaneProductProfileRecord,
    decision: ReleaseReviewDecisionRecord,
) -> tuple[ArtifactIdentityManifest, ReleaseVersion]:
    """The accepted Odoo build's release identity, recomputed from its manifest and
    the current website-settings intent."""
    artifact = store.read_artifact_manifest(decision.checklist.candidate.artifact_id)
    return artifact, _odoo_release_version(store, profile, artifact, "testing")


class AcceptedReleaseRefused(click.ClickException):
    """A saved Odoo release decision no longer admits its own build."""

    def __init__(
        self, code: Literal["release_record_missing", "release_changed", "release_not_accepted"]
    ):
        super().__init__(
            {
                "release_record_missing": "The accepted release has no recorded testing qualification.",
                "release_changed": "Production or the accepted release changed after the decision.",
                "release_not_accepted": "The accepted release is no longer approved.",
            }[code]
        )
        self.code = code


def accepted_release_source(
    *,
    record_store: object,
    profile: LaunchplaneProductProfileRecord,
    decision: ReleaseReviewDecisionRecord,
    require_publication: bool = True,
) -> ReleaseTupleRecord:
    """Return the testing release an Odoo decision accepted, as testing qualified it then.

    The decision and its saved checklist are the promotion's inputs. A later merge that
    moves testing, or an unavailable source-control read, cannot change or stop them.
    Live production, settings and authority facts are still read now.
    """
    from control_plane.contracts.deployment_record import deployment_record_passed
    from control_plane.release_tuples import build_release_tuple_record_from_artifact_manifest

    store = cast(ReleaseReviewStore, record_store)
    checklist = decision.checklist
    latest = store.list_release_review_decision_records(product=profile.product, limit=1)
    if (
        profile.driver_id != "odoo"
        or decision.product != profile.product
        or repository_key(checklist.repository) != repository_key(profile.repository)
        or checklist.owner_github_id != profile.owner.github_id
        or checklist_digest(checklist) != decision.checklist_digest
        or decision.decision not in ("accepted", "temporary_hotfix", "overridden")
        or require_publication
        and not decision.release_issue_url
        or not latest
        or latest[0].record_id != decision.record_id
    ):
        raise AcceptedReleaseRefused("release_not_accepted")
    lane = next((lane for lane in profile.lanes if lane.instance == "testing"), None)
    prod_lane = next((lane for lane in profile.lanes if lane.instance == "prod"), None)
    try:
        if lane is None or prod_lane is None:
            raise ReleaseEvidenceUnavailable("testing_lane_missing")
        production = release_version(store=store, profile=profile, instance="prod")
        artifact, candidate = accepted_release_candidate(store, profile, decision)
        decided_at = _instant(decision.decided_at)
        if decided_at is None:
            raise ValueError("decision time is unreadable")
        qualified: DeploymentRecord | None = next(
            (
                record
                for record in cast(Any, store).list_deployment_records(
                    context_name=lane.context,
                    instance_name="testing",
                    artifact_id=artifact.artifact_id,
                )
                if deployment_record_passed(record)
                and record.artifact_identity is not None
                and record.artifact_identity.artifact_id == artifact.artifact_id
                # A recorded commit must be the accepted one; the manifest binds the rest.
                and (
                    not re.fullmatch(r"[0-9a-fA-F]{7,40}", record.source_git_ref)
                    or artifact.source_commit.lower().startswith(record.source_git_ref.lower())
                )
                and (finished := _instant(record.deploy.finished_at)) is not None
                and finished <= decided_at
            ),
            None,
        )
    except (FileNotFoundError, ValueError) as error:
        raise AcceptedReleaseRefused("release_record_missing") from error
    if production != checklist.production or candidate != checklist.candidate:
        raise AcceptedReleaseRefused("release_changed")
    if qualified is None:
        raise AcceptedReleaseRefused("release_record_missing")
    intent: OdooInstanceOverrideRecord | None
    try:
        intent = cast(Any, store).read_odoo_instance_override_record(
            context_name=prod_lane.context, instance_name="prod"
        )
    except FileNotFoundError:
        intent = None
    if intent is not None and (
        not intent.last_apply.website_settings_verified
        and (intent.website_settings or intent.last_apply.website_settings)
        or intent.website_settings is not None
        and intent.website_settings.artifact_id != artifact.artifact_id
    ):
        raise AcceptedReleaseRefused("release_not_accepted")
    if checklist.website_settings is not None and not matches_production_origin(
        store, prod_lane, checklist.website_settings
    ):
        raise AcceptedReleaseRefused("release_not_accepted")
    if profile.production_use == "prelaunch" and decision.acceptance_source != "director_standing":
        from control_plane.odoo_website_indexing import production_origin

        if production_origin(store, profile) != checklist.first_live_origin:
            raise AcceptedReleaseRefused("release_changed")
    if decision.decision != "overridden" and checklist_blockers(checklist, profile=profile):
        raise AcceptedReleaseRefused("release_not_accepted")
    return build_release_tuple_record_from_artifact_manifest(
        context_name=lane.context,
        channel_name="testing",
        artifact_manifest=artifact,
        deployment_record_id=qualified.record_id,
        minted_at=qualified.deploy.finished_at or decision.decided_at,
    )


class ProductionChangeRequiresPromotion(click.ClickException):
    """A direct deploy tried to change what a live production lane runs."""

    code = "promotion_required"


def require_unchanged_production_artifact(
    *,
    record_store: object,
    product: str,
    instance: str,
    artifact_id: str,
    deploy_reference: str = "",
) -> None:
    """Direct deploys may redeploy live production; changing it goes through promotion,
    which carries the release and backup gates. Rollback is the recovery path. An
    empty artifact_id redeploys what production runs."""
    if instance.strip().lower() != "prod" or not artifact_id:
        return
    store = cast(ReleaseReviewStore, record_store)
    profile = store.read_product_profile_record(product)
    if profile.prelaunch_bootstrap_authorized:
        return
    try:
        production = release_version(store=store, profile=profile, instance="prod")
        deployed_image = production.artifact_id
        if deploy_reference.strip():
            # The provider deploys the tag, so it must name the image production runs.
            lane = next(lane for lane in profile.lanes if lane.instance == "prod")
            identity = store.read_environment_inventory(
                context_name=lane.context, instance_name="prod"
            ).runtime_identity
            deployed_image = identity.image_reference if identity is not None else ""
    except ReleaseEvidenceUnavailable as error:
        raise ProductionChangeRequiresPromotion(
            f"{error} A direct deploy cannot establish production; promote the release, "
            "or record the product as prelaunch to bootstrap it."
        ) from error
    except FileNotFoundError as error:
        raise ProductionChangeRequiresPromotion(
            "Production has no recorded deployed image; promote the release."
        ) from error
    requested_image = deploy_reference.strip() or artifact_id
    if artifact_id != production.artifact_id or requested_image != deployed_image:
        raise ProductionChangeRequiresPromotion(
            "A direct deploy cannot change the artifact production runs; "
            "promote the release, or roll back to recover."
        )
