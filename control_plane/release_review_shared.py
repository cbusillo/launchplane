import click
from typing import TYPE_CHECKING, cast

from control_plane.artifact_release_inputs import (
    verified_release_inputs,
    repository_key,
)
from control_plane.contracts.artifact_identity import ArtifactIdentityManifest
from control_plane.client_test_notes import client_test_notes
from control_plane.contracts.release_review import (
    ReleaseChecklist,
    ReleaseReviewItem,
    SharedSourceReview,
)
from control_plane.release_review_github import (
    GitHubRead,
    pull_requests_missing_owner_test_notes,
    read_release_changes,
    recorded_input_removal_decisions,
)
from control_plane.merge_admission import require_merge_admission_record_store
from control_plane.merge_train_policy_source import (
    MergeTrainPolicyStoreMissingError,
    resolve_merge_train_policy_record,
)
from control_plane.repository_evidence import RepositoryEvidenceError, read_github_changed_files

if TYPE_CHECKING:
    from control_plane.release_review import ReleaseReviewStore


def _train_landed_this_head(store: object, repository: str, item: ReleaseReviewItem) -> bool:
    try:
        records = require_merge_admission_record_store(store)
    except TypeError:
        return False
    return any(
        outcome.status == "landed"
        for admission in records.list_merge_admission_records(
            repository=repository, pull_request_number=item.pull_request_number
        )
        if admission.pull_request_head_sha == item.head_sha
        for outcome in records.list_merge_landing_outcome_records(
            admission_id=admission.admission_id
        )
    )


def _accepted_input_changes(
    *,
    checklist: ReleaseChecklist,
    read: GitHubRead,
    store: "ReleaseReviewStore",
) -> tuple[ReleaseReviewItem, ...]:
    from control_plane.release_invitation_changes import InvitationEvidenceStore, _release_items

    covered = []
    for repository, change in _release_items(cast(InvitationEvidenceStore, store), checklist):
        if repository != checklist.repository:
            continue
        item = change.item
        try:
            files = read_github_changed_files(
                request=read,
                repository_path=repository,
                pull_request_number=item.pull_request_number,
                max_file_pages=30,
            )
        except (RepositoryEvidenceError, ValueError, click.ClickException):
            return ()
        if not any(file.path in {"workspace.toml", "artifact-inputs.toml"} for file in files):
            continue
        notes = client_test_notes(item.owner_test_notes)
        if (
            not item.owner_test_notes.strip()
            or item.client_test_notes_error
            or notes.error
            or pull_requests_missing_owner_test_notes(item.owner_test_notes)
        ):
            return ()
        decisions = store.list_product_review_decision_records(
            repository=repository, pull_request_number=item.pull_request_number
        )
        owner_decisions = [
            decision
            for decision in decisions
            if decision.product == checklist.product
            and decision.owner_github_id == checklist.owner_github_id
        ]
        latest = max(
            owner_decisions,
            key=lambda decision: (decision.decided_at, decision.record_id),
            default=None,
        )
        client_accepted = latest is not None and latest.decision == "accepted"
        client_has_not_rejected = latest is None or client_accepted
        if client_accepted and latest is not None and latest.head_sha == item.head_sha:
            covered.append(item.model_copy(update={"already_reviewed": True}))
        elif (
            client_has_not_rejected
            and not notes.review_required
            and _train_landed_this_head(store, repository, item)
        ):
            covered.append(item)
        else:
            return ()
    return tuple(covered)


def _selectors(artifact: ArtifactIdentityManifest, repository: str) -> dict[str, str]:
    sources = {repository_key(source.repository): source.ref for source in artifact.addon_sources}
    selectors: dict[str, str] = {}
    for selector in artifact.addon_selectors:
        key = repository_key(selector.repository)
        if key == repository_key(repository):
            continue
        if key in selectors or sources.get(key) != selector.resolved_ref:
            raise ValueError("Shared selector does not identify its artifact source.")
        selectors[key] = selector.selector
    return selectors


def _trusted_decision_authors(store: object, repository: str) -> set[int]:
    try:
        policy = resolve_merge_train_policy_record(store).policy
    except MergeTrainPolicyStoreMissingError:
        return set()
    return {
        actor
        for target in policy.policies
        if target.repository.casefold() == repository.casefold()
        for actor in target.enqueue.trusted_automation_github_user_ids
    }


def read_shared_source_changes(
    *,
    production: ArtifactIdentityManifest,
    candidate: ArtifactIdentityManifest,
    repository: str,
    read: GitHubRead,
    preview_hosts: tuple[str, ...] = (),
    review_label: str = "owner-review",
    policy_store: object = None,
    product_checklist: ReleaseChecklist | None = None,
) -> tuple[tuple[SharedSourceReview, ...], tuple[str, ...], dict[str, str]]:
    before_inputs, before_unknown = verified_release_inputs(production)
    after_inputs, after_unknown = verified_release_inputs(candidate)
    unexplained = list(dict.fromkeys((*before_unknown, *after_unknown)))
    transitions = {}
    removals = {}
    ranges = set()
    for name in sorted(before_inputs.keys() | after_inputs.keys()):
        before = before_inputs.get(name)
        after = after_inputs.get(name)
        if any(
            source is not None
            and source.repository == repository_key(repository)
            and source.commit != commit
            for source, commit in (
                (before, production.source_commit),
                (after, candidate.source_commit),
            )
        ):
            unexplained.append(f"{name}: UNKNOWN source differs from the product commit.")
            continue
        if before is None or after is None:
            transitions[name] = (
                f"{name}: UNKNOWN input was added or removed without review coverage."
            )
            if before is not None and before.has_source_identity:
                removals[name] = before.repository
            continue
        if not before.has_source_identity or not after.has_source_identity:
            continue
        if before.repository != after.repository:
            transitions[name] = (
                f"{name}: UNKNOWN source repository changed without review coverage."
            )
            continue
        if before.repository == repository_key(repository):
            continue
        if before.commit != after.commit:
            ranges.add((before.repository, before.commit, after.commit))
    try:
        before_selectors = _selectors(production, repository)
        after_selectors = _selectors(candidate, repository)
    except ValueError:
        before_selectors, after_selectors = {}, {}
        unexplained.append("Shared release input source selection is UNKNOWN or ambiguous.")
    reviews = []
    removed_input_decisions = {}
    if transitions:
        coverage: tuple[ReleaseReviewItem, ...] = ()
        if product_checklist is not None and policy_store is not None:
            try:
                coverage = _accepted_input_changes(
                    checklist=product_checklist,
                    read=read,
                    store=cast("ReleaseReviewStore", policy_store),
                )
            except (ValueError, click.ClickException):
                coverage = ()
        if coverage:
            names = ", ".join(transitions)
            reviews.append(
                SharedSourceReview(
                    repository=repository,
                    production_commit=production.source_commit,
                    candidate_commit=candidate.source_commit,
                    items=tuple(
                        item.model_copy(
                            update={"title": f"{names}: input transition; {item.title}"}
                        )
                        for item in coverage
                    ),
                )
            )
        else:
            decisions = (
                recorded_input_removal_decisions(
                    read=read,
                    repository=repository,
                    artifact_id=candidate.artifact_id,
                    trusted_authors=_trusted_decision_authors(policy_store, repository),
                )
                if removals
                else {}
            )
            for name, source_repository in removals.items():
                aliases = [name.casefold()]
                if name.startswith("Addon "):
                    aliases.append(source_repository)
                    short = source_repository.rsplit("/", 1)[-1]
                    if (
                        sum(
                            other.startswith("Addon ") and other.endswith(f"/{short}")
                            for other in before_inputs.keys() | after_inputs.keys()
                        )
                        == 1
                    ):
                        aliases.append(short)
                if reference := next(
                    (decisions[alias] for alias in aliases if alias in decisions), ""
                ):
                    removed_input_decisions[name] = reference
            unexplained.extend(
                blocker
                for name, blocker in transitions.items()
                if name not in removed_input_decisions
            )
    for key in sorted(after_selectors):
        if before_selectors.get(key) != after_selectors.get(key):
            unexplained.append(
                f"Shared release input {key} changed its source selection without review coverage."
            )
    for key, production_commit, candidate_commit in sorted(ranges):
        try:
            items, untracked = read_release_changes(
                repository=key,
                production_commit=production_commit,
                candidate_commit=candidate_commit,
                read=read,
                preview_hosts=preview_hosts,
                review_label=review_label,
                policy_store=policy_store,
            )
        except (ValueError, click.ClickException):
            # Preserve the existing release-scoped admin review path. Client
            # acceptance still cannot waive unavailable shared coverage.
            unexplained.append(
                f"Shared release input {key} could not be fully reviewed "
                f"({production_commit} to {candidate_commit}). Admin review is required."
            )
            continue
        reviews.append(
            SharedSourceReview(
                repository=key,
                production_commit=production_commit,
                candidate_commit=candidate_commit,
                items=items,
                untracked_commits=untracked,
            )
        )
    return tuple(reviews), tuple(dict.fromkeys(unexplained)), removed_input_decisions
