"""Client decisions about the complete change being promoted to production."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from control_plane.contracts.artifact_release_compatibility import ReleaseDatabaseCompatibility
from control_plane.contracts.odoo_website_settings import OdooWebsiteSettingsIntent
from control_plane.contracts.generic_web_release_settings import GenericWebReleaseSettings


class ReleaseVersion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_id: str = Field(min_length=1)
    source_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    shared_addons_digest: str = ""
    runtime_settings: GenericWebReleaseSettings | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra={"x-launchplane-optional-response": True},
    )
    website_settings_sha256: str = Field(
        default="",
        exclude_if=lambda value: not value,
        json_schema_extra={"x-launchplane-optional-response": True},
    )


class AbsentProduction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    state: Literal["absent"] = "absent"
    authority_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    recovery_backup_root: str = Field(min_length=1)

    @property
    def artifact_id(self) -> str:
        return ""

    @property
    def source_commit(self) -> str:
        return ""

    @property
    def shared_addons_digest(self) -> str:
        return ""

    @property
    def website_settings_sha256(self) -> str:
        return ""

    @property
    def runtime_settings(self) -> GenericWebReleaseSettings | None:
        return None


class ReleaseReviewItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    pull_request_number: int = Field(ge=1)
    title: str
    url: str
    head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    merge_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    owner_test_notes: str
    already_reviewed: bool = False
    client_test_notes_error: str = Field(
        default="",
        exclude_if=lambda value: not value,
        json_schema_extra={"x-launchplane-optional-response": True},
    )
    preview_era_notes: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        json_schema_extra={"x-launchplane-optional-response": True},
    )


class SharedSourceReview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    repository: str
    production_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    candidate_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    items: tuple[ReleaseReviewItem, ...]
    untracked_commits: tuple[str, ...] = ()


class InitialVersionSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    repository: str = Field(min_length=1)
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")


class InitialVersionReview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    sources: tuple[InitialVersionSource, ...]
    artifact_manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    image_reference: str
    target_context: str
    target_name: str
    runtime_values: dict[str, str]
    managed_secret_keys: tuple[str, ...]
    client_test_notes: str = ""


class InitialVersionTestNotes(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    inputs_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    client_test_notes: str = Field(min_length=1, max_length=16000)


class ReleaseChecklist(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    product: str
    repository: str
    owner_github_id: str
    testing_url: str
    production: ReleaseVersion | AbsentProduction
    candidate: ReleaseVersion
    items: tuple[ReleaseReviewItem, ...]
    untracked_commits: tuple[str, ...] = ()
    additional_changes: tuple[str, ...] = ()
    removed_input_decisions: dict[str, str] = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
        json_schema_extra={"x-launchplane-optional-response": True},
    )
    initial_version: InitialVersionReview | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra={"x-launchplane-optional-response": True},
    )
    first_live_origin: str = Field(
        default="",
        exclude_if=lambda value: not value,
        json_schema_extra={"x-launchplane-optional-response": True},
    )
    website_settings: OdooWebsiteSettingsIntent | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra={"x-launchplane-optional-response": True},
    )
    production_website_settings: OdooWebsiteSettingsIntent | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra={"x-launchplane-optional-response": True},
    )
    # Preserve the serialized shape and digest of historical website-only decisions.
    shared_sources: tuple[SharedSourceReview, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
        json_schema_extra={"x-launchplane-optional-response": True},
    )
    database_compatibility: ReleaseDatabaseCompatibility | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra={"x-launchplane-optional-response": True},
    )

    @model_validator(mode="after")
    def validate_database_compatibility(self) -> "ReleaseChecklist":
        for settings, version in (
            (self.website_settings, self.candidate),
            (self.production_website_settings, self.production),
        ):
            if (settings is None) != (not version.website_settings_sha256):
                raise ValueError("Website settings snapshot and digest must be present together.")
            if settings is not None and (
                settings.artifact_id != version.artifact_id
                or settings.settings.digest != version.website_settings_sha256
            ):
                raise ValueError("Website settings must match the reviewed artifact and digest.")
        compatibility = self.database_compatibility
        if compatibility is not None and (
            compatibility.production_artifact_id != self.production.artifact_id
            or compatibility.candidate_artifact_id != self.candidate.artifact_id
        ):
            raise ValueError("release compatibility must identify the checklist artifact tuple")
        return self


# "temporary_hotfix": the Director ships a fix for live breakage before the Client
# accepts it; the Client then reviews that exact candidate like any release.
ReleaseDecision = Literal["accepted", "changes_requested", "overridden", "temporary_hotfix"]
# What a decision runs, fixed when it is recorded: "" starts nothing. "rollback" is the
# Client's request for changes to a live temporary hotfix, which returns production to
# their last accepted release.
AcceptanceReleaseStart = Literal["", "promote", "promote_with_rollback_drill"]
ReleaseStart = Literal[AcceptanceReleaseStart, "rollback"]


class ReleaseReviewDecisionRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    record_id: str = Field(min_length=1)
    product: str = Field(min_length=1)
    checklist_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    checklist: ReleaseChecklist
    decision: ReleaseDecision
    reason: str = Field(default="", max_length=4000)
    release_during_business_hours: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        json_schema_extra={"x-launchplane-optional-response": True},
    )
    actor_github_id: str = Field(pattern=r"^[0-9]+$")
    actor_github_login: str = Field(min_length=1)
    decided_at: str = Field(min_length=1)
    release_issue_url: str = ""
    # Omitted when empty, so decisions recorded before acceptance started releases
    # serialize as they did.
    release_start: ReleaseStart = Field(default="", exclude_if=lambda value: value == "")

    acceptance_source: Literal["client_session", "director_standing"] = Field(
        default="client_session", exclude_if=lambda value: value == "client_session"
    )

    @model_validator(mode="after")
    def validate_decision(self) -> "ReleaseReviewDecisionRecord":
        if self.release_during_business_hours and (
            self.decision not in {"accepted", "temporary_hotfix"} or not self.reason.strip()
        ):
            raise ValueError(
                "A business-hours escape requires acceptance or a hotfix and a reason."
            )
        if self.product != self.checklist.product:
            raise ValueError("Release decision and checklist products must match.")
        if self.decision != "accepted" and not self.reason.strip():
            raise ValueError("Requesting changes or overriding requires a reason.")
        if (
            self.decision not in ("overridden", "temporary_hotfix")
            and self.actor_github_id != self.checklist.owner_github_id
        ):
            raise ValueError("Only the product's Client can accept or request changes.")
        if self.decision == "temporary_hotfix" and (
            self.actor_github_id == self.checklist.owner_github_id
            or self.release_start != "promote"
        ):
            raise ValueError("A temporary hotfix is the Director's promotion, never the Client's.")
        if self.acceptance_source == "director_standing" and self.decision != "accepted":
            raise ValueError("Standing acceptance can only record acceptance.")
        if self.release_start == "rollback" and self.decision != "changes_requested":
            raise ValueError("Only the Client's request for changes rolls back a hotfix.")
        if self.release_start not in ("", "rollback") and self.decision not in (
            "accepted",
            "temporary_hotfix",
        ):
            raise ValueError("Only the Client's acceptance starts a release.")
        return self


# Why the release checklist could not be compiled. Fixed codes only: the
# underlying errors can carry private URLs, so they never reach a response.
ReleaseEvidenceReason = Literal[
    "testing_lane_missing",
    "source_control_access_unavailable",
    "production_identity_missing",
    "candidate_identity_missing",
    "production_settings_unavailable",
    "candidate_operation_unresolved",
    "release_record_missing",
    "github_read_failed",
]


class ReleaseReviewStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    required: bool = True
    approved: bool = False
    no_new_release: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        json_schema_extra={"x-launchplane-optional-response": True},
    )
    checklist_complete: bool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra={"x-launchplane-optional-response": True},
    )
    checklist: ReleaseChecklist | None = None
    checklist_digest: str = ""
    blockers: tuple[str, ...] = ()
    latest_decision: ReleaseReviewDecisionRecord | None = None
    unavailable_reason: ReleaseEvidenceReason | None = None
    # Delivery-only annotation, outside the checklist digest and release gates.
    invitation_notes_error: str = Field(
        default="",
        exclude_if=lambda value: not value,
        json_schema_extra={"x-launchplane-optional-response": True},
    )
