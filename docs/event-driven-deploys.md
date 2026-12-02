# Event-Driven Deploys

Status: issue #2605. The receiver, the reconciler, its acting on testing and
previews, and the staff-testing hold on the testing lane are built. Its pull
request feedback is built (#2659). Generic-web testing lanes deploy from the
reconciler too (#2742), and so do generic-web previews (#2740). Depends on
[artifact provenance](artifact-provenance.md).

A product repository never calls Launchplane. Launchplane hears GitHub's
events for the product's repository, verifies the build, and deploys it.

## Events

Launchplane receives the webhook of the GitHub App its merge train already
uses (the App is installed on every product repository). One receiver,
`POST /v1/github/app-webhook`, takes `workflow_run` and `pull_request`
deliveries for deploy reconciliation. Opted-in source checks also consume
`push` and `merge_group` deliveries as described below. Message events also wake the existing [attention readers](request-attention.md#message-events). Other events are
acknowledged and ignored.

Events carry no instructions. An event only says which target to look at
again:

- a completed `workflow_run` of the product's `.github/workflows/build.yml`
  from a `push`: the product's **testing** target;
- a completed build from a `pull_request`, or a PR opened, reopened,
  synchronized, labeled, unlabeled, closed or retargeted to another base: that
  PR's **preview** target. Label events only matter for the Client mention
  below, and a retarget only re-checks an acceptance carried on the old base;
  neither creates or removes a preview.

Launchplane re-reads every fact it acts on through the GitHub API with the
product's read-only build-provenance token (`verify_build_artifact`). A
forged or replayed delivery can at most cause a reconcile that finds nothing
to do.

## Receiving

1. Verify `X-Hub-Signature-256` with the App's webhook secret. The secret is
   a Launchplane managed secret, not service env, and it is used for nothing
   else.
2. Map `repository.id` through Launchplane's repository inventory, which is
   the authority for immutable repository ids: the current tracked inventory
   record with that `repository_id` names a `repository`, and exactly one
   active product profile must have that `repository` (compared
   case-insensitively). A repository that is missing from the inventory,
   retired there, or names no active profile or more than one is ignored
   (`repository_not_mapped`). No per-product grant or profile write is
   needed; the repository only has to be tracked in the inventory. Ids stored
   on a profile are an optional cross-check: when present they must equal the
   inventory's, or the delivery is ignored (`repository_identity_mismatch`).
   The reconcile, its build-provenance token and Launchplane's reconcile
   grant read the same inventory identity and fail closed without it. See
   [records.md](records.md#product-repository-identity).
3. In one transaction, record the delivery by `X-GitHub-Delivery` and
   request a reconcile of the target. Only then return `202`. A repeated
   delivery id does nothing. A crash before the commit returns an error, and
   GitHub redelivers.

There is at most one pending reconcile per target. A new request for a
target that already has one pending is folded into it, so bursts of events,
redeliveries and the sweep cost one reconcile.

## Reconciling

The existing Odoo worker claims pending reconciles. Each one reads current
state and makes the target match it, under the target's existing mutation
reservation. The webhook request never waits on a deploy.

Testing source reads use conditional GitHub requests with the existing bounded,
credential-scoped process cache. An unchanged history still needs GitHub's 304
confirmation; cached history never substitutes for a refused or failed read.
Renewed tokens reuse validators only for the same verified App, installation,
repository and permission scope; every read uses the current token.
A classified GitHub rate limit leaves testing reconciliation pending until the
reset or Retry-After deadline, with a one-minute minimum backoff. The saved
deadline survives worker restarts and new webhook requests. This pre-deployment
wait emits no failure feedback or testing-delivery incident; authorization,
artifact and provider failures retain their existing handling. Earlier incidents
remain until the normal supported recovery proves their resolution.

- **testing:** the desired artifact is the newest commit on the default
  branch's first-parent history that has a verified release build. A late
  build of an older commit is never desired while a newer one exists, so it
  cannot replace a newer deploy.
  - Selection refuses an incomplete read: the run list must include the running
    commit and its recorded build run. A generic-web baseline deployed before
    the Build contract may instead use its recorded source and immutable image
    digest (including a digest-pinned artifact ID paired with a provider SHA
    tag), only when the successful Build inventory is complete with distinct
    run ids and no recorded build run is missing. First-parent history must
    reach the running commit in either case. The candidate still needs verified
    Build/manifest evidence and the forward-only movement checks below. The
    saved plan includes run and history counts, rejected builds, and whether
    recorded runtime identity supplied baseline evidence. Each `rejected_builds`
    entry records `commit`, `run_id` (null until verification selects a run),
    a fixed `code` from `BuildProvenanceReasonCode`, and admin-only `error`
    text. Agent-facing readers use the code and run id; the error can contain
    upstream response text and API paths. Missing evidence
    leaves the lane unchanged with a recorded reason.
  - If testing already runs the desired artifact, stop unless its declared
    application testing inputs, product qualification or native Odoo worker route
    need the existing deployment path again, as described below.
  - A published native Odoo copy's owned route is observed from its current
    immutable publication, runtime identity and running worker mode. An exact
    matching route, including threaded HTTP, needs no deploy. A missing evented
    overlay or an obsolete overlay queues the ordinary existing-data testing
    deployment under the reconciler's existing authority. It pins the current
    inventory artifact and refuses empty-data initialization. This uses the
    existing artifact attempt chain and failed-attempt budget; active or uncertain
    originals and staff holds still stop delivery. Unavailable route evidence or
    changed publication, target or resource custody waits with
    `testing_runtime_unverified`. The observation writes no provider state.
  - Odoo existing-data reconciliation waits with `testing_restore_required` if
    this target's latest attempted restore lacks completion proof. A later failed
    maintenance deploy or a newer artifact cannot repair that missing data.
    Complete a governed target replacement with `data_source_mode=upstream_restore`,
    or prepare an isolated fresh testing generation through the supported bootstrap
    path. These remain separate operations with their normal safety checks; the
    automatic deploy does not create an empty database or replay the failed restore.
    A completed generation needs no legacy bootstrap queue receipt for an
    existing-data deploy. The generation reader still checks native publication
    custody or legacy adoption. An unfinished generation needs its original queue
    preparation and sanitized restore before maintenance. Native publication does
    not mint the ordinary testing release tuple; the outstanding verified build
    can still need its first ordinary ship before release review or promotion.
    Drill records name their selected database. When a no-effect drill restores
    the prior completed generation on the same target, its unused candidate
    database does not hold maintenance of the restored selection. Untagged
    historical restore records still require completion proof.
  - Otherwise, `record_verified_build_artifact` and queue the stable target
    replacement for the testing lane. Its idempotency key is the lane plus
    the artifact id, so a crashed or repeated reconcile can't queue it twice.
  - An active attempt (including one awaiting provider reconciliation) is
    reported, never bypassed. When the last attempt ended (failed, cancelled,
    or passed but testing's artifact or native route now differs), the next attempt's
    key names the attempt before it. A testing replacement retains its original
    execution failure and deployment record separately from a provider-recovery
    disposition. Recovery cancellation after observed provider quiescence does not
    replace that failure with a generic cancellation reason. Structured operation
    reads identify Launchplane's recovery cancellation without exposing caller or
    provider free text. After three failed attempts of one
    artifact the reconcile fails until a newer build or an explicit reviewed
    [testing retry](testing-deploy-retry.md) re-arms the exact artifact's budget
    while retaining data. The service fences inventory and release-tuple changes,
    preserves failed-operation history and reuses the reconciler's deploy path.
  - That operation already runs Odoo post-deploy, so there is no separate
    post-deploy step.
  - **Generic-web:** the reconcile deploys the verified image itself, in
    process, through the generic-web deploy route's durable provider
    operation, under reservation scope `launchplane-reconcile:<product>`.
    The request keeps the verified digest as its artifact identity and supplies
    the same repository's canonical `sha-<source_commit>` tag as the provider
    deploy reference, as required by Dokploy application targets. Recovery uses
    the exact retained request, including that reference; legacy saved-plan
    reconstruction retains its original digest-only shape and fingerprint.
    Nothing goes to the artifact store; the deploy records the image as the
    lane's runtime identity. Its key is the desired digest, the stored lane
    authority, and the deployment record testing ran when the deploy
    was decided, so a repeated reconcile
    replays a recorded result instead of deploying again. Every deploy and
    rollback records a new deployment, so a lane changed since (even back to the
    same older image) gets the desired image again. A replayed success whose
    image Launchplane's testing record does not show (a deploy recovery that
    closed out from runtime evidence records none) fails the reconcile instead of
    being announced; the next verified build or an admin deploy records it. A deploy whose
    provider outcome is unknown stays reserved for generic-web deploy recovery
    and fails the reconcile until it settles, including when current inventory
    points at an image whose referenced deployment still has pending qualification.
    That image identity is not an already-qualified result. Explicit native
    terminal failure settlement ends that reservation. If ordinary planning selects
    a deploy, returning to the settled predecessor's exact inputs receives a
    deterministic successor, including on a fresh lane; an unknown successor needs
    its own settlement. Settlement does not override already-deployed or
    failed-qualification decisions when inventory already has the desired image.
    A newer build, changed lane or deliberate new-key deploy can supply the next
    attempt.
    An ordinary recorded failure is not retried until a newer build or the lane
    changes. A complete, correlated terminal provider failure before any
    application/post-deploy
    executor runs commits a durable failed result (HTTP 502), including its
    provider deployment ID and times. Timeouts and incomplete/ambiguous provider
    evidence remain unknown; a failed untitled job must settle as the sole new
    deployment just as a successful one does. Before the first provider write,
    the deploy record retains value-free target/title and pre-dispatch deployment
    references alongside the reservation's immutable original event request.
    The self-deploy admission/drain contract is in
    [release review](release-review.md#a-control-plane-replacement-drains-release-effects-first).
    Changes to
    the tracked target's source/configuration and provider binding, applicable global/context/lane
    runtime settings, or effective runtime-secret bindings/versions allow a
    real retry of the same digest. Target and settings writes identify their
    configuration by content, excluding audit timestamps. The service's existing
    keyed fingerprint protects plaintext target/settings values; managed-secret
    values are neither read nor hashed for the key. Identical stored authority
    replays the failure. Rotating the service's active encryption key also changes
    this keyed identity and permits a fresh attempt of a known failure. Upgrading
    from the earlier key format likewise permits one fresh attempt of a previously
    recorded failure without a configuration change. The existing
    provider-target reservation still fences an unknown or concurrent operation.
    Before using a new authority key, the reconciler also checks held attempts
    for its testing lane. Matching provider target and
    deploy request reuse the held attempt's key for normal observation/recovery.
    Application testing attempts with managed inputs can settle obsolete
    captured inputs or a superseded candidate under the original lease when
    provider absence and the durable journal prove no image mutation. Any
    original schedule baseline is restored and verified first, while an
    inherited hold on an earlier unqualified image stays paused. The failed
    original retains its input evidence; a fresh candidate earns its own
    readback receipt. Unknown image effects remain fenced. A return to a
    settled predecessor's exact inputs receives a deterministic successor key.
    If an independent inventory correction invalidates an automatic application
    testing attempt before its first provider effect, the controller can complete
    that original as failed under its current lease. This requires the exact
    persisted pending deployment and unchanged empty execution receipt, with no
    effect checkpoint or settled image. The corrected inventory is preserved;
    it never becomes the original receipt's baseline. The failed outcome belongs
    to the completed operation; its pending deployment intent stays unchanged.
    If completion is interrupted, native lease expiry and absence recovery must
    re-prove and complete that original before any successor is allowed. The
    next reconcile uses the same deterministic successor chain. Missing evidence,
    uncertain effects or failed publication/completion retain the original fence.
    Manual deploy and recovery callers keep their existing baseline-refusal behavior.
    A typed safety refusal after a successful image-save reply and before the
    deploy trigger has its own durable phase. With current target authority,
    exact original-lease evidence and fresh deployment absence, the same
    controller settles it failed while preserving the original receipt and
    holding schedules. It never restores schedules or dispatches the saved
    image. Revoked bindings need not be regranted; a fresh canonical operation
    uses valid current inputs and explicit provider-key retirement where needed.
    Retirement or target repointing remains an authority stop, with no cleanup
    writes to the old target. An uncertain save or crash earns no refusal proof.
    Otherwise a running attempt defers it, and an unknown or expired attempt
    requires generic-web deploy recovery first, even after a provider-binding
    repair moves the lane to another application.
    Provider-only edits outside Launchplane's
    records do not authorize a retry. A refusal
    before any provider change (a missing target, say) is tried again at the
    next event or sweep. The plan records `deploy_operation_status`,
    `deploy_status`, `post_deploy_status` and `deployment_record_id`, never the
    driver's message; a refusal's reason goes to the worker log only. A product on any other driver is held with
    `no_reconcile_deploy_for_driver`.
    For generic-web application testing with managed site inputs, a matching
    image also needs its successful deployment's readback-verified input receipt.
    Missing legacy evidence or changed site inputs uses this same deployment
    path once, preserving holds and original-operation recovery. Its separate
    keyed delivery fingerprint excludes global settings, worker credentials,
    other lanes and audit timestamps; required managed-secret provenance is
    part of it. Plaintext values never enter the request or recovery snapshot.
    A captured desired fingerprint alone is no proof of delivery: the original
    attempt must have durably recorded provider readback before triggering, and
    its provider deployment must succeed. Recovery preserves that original
    evidence without backfilling a legacy attempt from today's inputs. See
    [application testing delivery](private-testing-transport.md) for retirement,
    platform-credential and unchanged-reconcile behavior.
    Product browser behavior is checked by the product Build before its artifact
    manifest is published. Launchplane performs shared runtime and identity
    qualification. Retired VeriReel browser declarations hold reconciliation
    before provider effects until explicitly migrated through the reviewed
    generic-web transition after a checked product Build is available. Stored
    historical execution receipts and unknown-effect recovery remain readable;
    removing the browser executor does not settle or replay interrupted effects.
  - If the lane is busy, the reconcile stays pending and runs again after it.
  - While the testing lane is held for staff testing, the reconcile records
    its plan as held (`action: wait`, reason `staff_testing`) and deploys
    nothing; see [Staff-testing hold](#staff-testing-hold).
- **preview:** read the PR now.
  - A preview stays up until its pull request closes or merges. If the PR is
    open (a draft included) and its current head has a verified preview build,
    the desired state is a preview running that build. A closed or merged PR
    has no preview. Labels and draft state play no part (#2735).
  - Compare the desired state with the preview record's verified build (run
    id and attempt), source head, and immutable image digest, then apply or
    destroy. A new head, run, or attempt refreshes the preview even if the digest
    is unchanged. An unchanged exact build requires no provider work. Generic-web
    generations retain the verified `source_build`; legacy generations without
    that proof receive a normal verified refresh rather than claiming an exact
    build match. Forward-only build checks still refuse older runs and ancestors.
  - The manifest is not recorded in the artifact store. The preview's slug
    and URL come from the product profile as today. The result is posted on
    the PR; see [Pull request feedback](#pull-request-feedback).
  - An Odoo `preview_provenance_refused` retains its specific
    `preview_result_error_code` and `failure_trace_id`. The existing
    `handled_error_cause` service log binds that trace and plan ID to bounded
    source locations, without exception text or record contents. Follow the
    [existing-preview source-history contract](disposable-lanes.md) for missing
    origin evidence and its independent-recipient review route.
  - A snapshot Odoo preview without its Launchplane lifecycle record needs
    native restore custody before a refresh can supersede its original operation.
    The receipt, physical storage binding and database witness must prove an
    owned restore; unknown data leaves the original held. The same inspection
    runs before provider effects, including when a creation plan adopts an
    existing compose. Completed copies retain their data, and interrupted
    owned attempts stay pinned to their original snapshot. Observation and
    recovery of the original key remain available. An unowned legacy copy
    uses the [preserving destroy](legacy-preview-reconciliation.md#unrecorded-odoo-resources-with-retained-original-intent).
  - Read the PR state again after taking the preview's reservation and just
    before the provider apply; if it closed or moved its head, the reservation is released with no provider effect and the
    reconcile runs again.
  - Automatic Odoo refresh uses the explicit apply path's disposable-preview
    protection and resource qualification at each provider mutation boundary.
    Recorded use, staff holds, only-needed copies and shared production resources
    refuse refresh, including protection recorded after planning. An unchanged
    serving build needs no mutation. Fresh creation and unprotected refresh keep
    their existing UNKNOWN semantics without requiring a positive unused report.
    After protection clears, the next normal reconciliation retries the retained
    source intent through the same reservation and recovery rules.
  - A refused or failed destroy is attempted at most three times for the same
    preview lifecycle record, product-profile revision, context, and destroy
    reason. Busy operations, observation-only passes for unknown provider outcomes,
    retryable transport exceptions, transient storage errors, and
    moved PRs do not consume attempts. A generic-web terminal failure result still
    consumes an attempt even if its provider-side cause was an outage; the
    automatic limit does not reinterpret unstructured provider messages. Once
    exhausted, successful reconciliation passes record a held destroy with reason
    `preview_destroy_retry_limit` and complete the request
    without attempting another provider mutation. Odoo destroy attempts that return
    an unknown outcome consume the budget when a durable provider-effect checkpoint
    is reached, including
    retries proved safe by provider observation and execution that raises instead
    of returning a result. The runner
    continues to observe the fenced operation after exhaustion and can adopt its
    completion, but does not reacquire it for another automatic mutation. Temporary
    preflight or destination refusals while that operation needs observation do
    not consume attempts or prevent observation after the refusal is repaired;
    those passes still report the refusal rather than completing as held.
    Observation first uses the original issued destroy plan retained in the reconcile
    record, so removing the domain during destroy does not prevent observing the
    original compose. Fresh planning and destination checks still precede any
    mutation retry.
    Typed permanent read refusals remain bounded failures. A stale or incompatible
    retained plan falls back to fresh planning instead of preventing profile repairs.
    Older requests without a retained plan still need ready inputs; no target is
    guessed from a name or an error message.
    The plan retains `destroy_failed_attempts`,
    `last_failed_error_code`, `last_failed_error_summary`, and
    `destroy_retry_stop_reason`; the preview is not marked destroyed or removed.
    A changed lifecycle record, product-profile revision, or destroy reason permits
    a new bounded run;
    reopening the PR resumes normal preview reconciliation.
    Scheduled reconciliation tears down previews whose PR is confirmed closed
    or merged. It requires no usage, custody or data-origin facts, assertions,
    waivers or preview collectors. Open PR previews remain; unavailable PR state
    is held. Teardown preserves resources shared with another lane or production,
    including target aliases and credentials outside the destroy set.
    A failed creation with no lifecycle record remains a cleanup candidate when
    its retained original identifies the exact preview, including a completed
    failed creation or a failed recreation after an earlier retirement. The
    sweep stops revisiting completed originals once newer retirement is recorded.
    It uses the existing fresh provider inventory to select untracked PRs before
    reading their failed originals, rather than scanning all historical failures.
    Closed-PR reconciliation
    uses that original as its lifecycle token and rechecks its product, context,
    PR, target naming and exclusive ownership before effects. Existing executor
    exclusion, recovery grace, original schedule quiescence, target supersession
    and physical resource inspection still apply. A held reservation with no
    retained original intent no longer holds a closed PR's preview: fresh provider
    inventory and the reservation's current target name identify what exists, the
    recorded usage, only-needed-copy and production-sharing protections are rechecked
    before effects, and the sweep requests it. The cleanup never invents a serving generation.
    A qualified destroy may supersede a missing-original-intent reservation
    under the same target execution lock, expired-lease grace and exact-record
    compare-and-swap. It records the earlier operation as superseded, never as
    successful. An existing target's provider work must be quiescent; a provider-absent
    target is checked against complete stable compose inventories, name search
    and domain reads. A 404 or a successful deletion response alone is
    insufficient. The normal destroy then persists the destroyed lifecycle;
    the durable runner verifies its current record before reporting success.
    Missing-intent disposal does not claim that historical server-side jobs
    completed: it discards the closed PR's owned preview output and
    supersedes the old result as a failure. Retained original schedule proof is
    still required when observing or superseding an available original request.
    Missing recorded serving identity or incomplete provider evidence remains
    an explicit hold; do not reconstruct that identity from a 404.
    The first qualified cleanup has its own bounded retry budget. Reopened PRs,
    active executors and unknown provider outcomes remain protected. No
    production or whole-product retirement is authorized by this behavior.
  - Odoo preview addon settings explicitly supplied as
    `ODOO_INSTANCE_OVERRIDES_PAYLOAD_B64` in the managed preview scope survive generated
    website-bootstrap and import-source payloads. Generated bootstrap retains
    the preview's canonical URL, and template addon settings remain excluded.
    Only preview addon settings are carried over; other preview payload fields
    are superseded by generated settings. Composed settings use the template
    lane's protected/production store checks, canonical secret transport and
    delivered runtime keys. Invalid composed payloads fail before provider effects.
    Without generated settings, the original payload passes through unchanged.
  - **Odoo:** the apply or destroy issues the same service plan as the preview
    inputs route and runs it through `run_odoo_preview_apply_operation`, under
    reservation scope `launchplane-reconcile:<product>`. Its key is the PR,
    the verified build's run id and attempt (or `destroy`), and the preview's
    current lifecycle state, so a repeated reconcile replays it.
    Reconciliation reuses the retained issued plan for the same target binding,
    including an existing successor, while it is valid or completed without
    being superseded. Superseded attempts are followed to their successor.
    Changed bindings and expired unfinished plans receive a deterministic
    successor derived from the retained operation. That successor still requires
    the existing executor exclusion, original observation, grace, quiescence and
    compare-and-swap before any provider effect.
  - **Generic-web:** the build is verified with `verify_generic_web_build`
    (`purpose` `preview`), and the refresh or destroy runs in-process as the
    generic-web preview refresh and destroy routes do, driver extensions
    (VeriReel) included. The lease on the PR's reconcile request makes it the
    only writer; the worker renews that lease every third of its length while
    the reconcile runs, so a refresh longer than one lease keeps it, and a
    worker that stops loses it; a refresh that crashed is planned and run again, as a re-run
    of the product's old preview workflow was. The refresh waits until the
    preview's health endpoint reports the expected build, and the reconcile
    then records that as the generation's verification, so the preview serves
    it. A generation without that record serves nothing, so a refresh the
    worker stopped in the middle of runs again. A build run whose refresh failed
    is not retried until the PR has a new build run (a push, or a re-run of its
    Build workflow). Driver and provider text goes to the worker log only; the
    plan and the PR comment carry statuses.

Each target keeps one reconcile request with its state, attempt count, last
plan and last error. `GET /v1/product-profiles/{product}/reconcile-requests`
returns them to a caller with `product_profile.read` on the product, so an
event-driven preview or testing deploy can be checked without service logs.
It includes every recorded target for that product rather than using the
worker's queue page limit.
The last plan's `timing` records `requested_at`, `started_at`,
`planning_finished_at` and `feedback_finished_at`. These boundaries separate
the time this pass became pending, reconcile work and comment publication.
Coalescing can preserve an earlier pending time or requeue at completion of
an earlier pass. `requested_at` is not a webhook receipt timestamp; use the
persisted delivery record for that boundary. An Odoo deployment's queued
operation has its own start and terminal timestamps.
They describe the latest attempt, not a retained history of earlier passes.
Completed in-place Odoo replacements retain `provider_deploy`, `post_deploy`,
`readiness` and, when required, `runtime_identity` start/finish timestamp pairs
in the deployment's `runtime_source`. A missing finish marks an incomplete
phase. The deployment finish follows required identity verification.
Exact commit SHAs and `sha256:` digests come back as they are, and so do the
ids Launchplane records itself: the GitHub delivery id and the plan's top-level
`*_id` fields, when they are a UUID or a `name-<hex>` id; those ids also stay
readable where the last error names them. Every other
string in the plan and error goes through the shared redactor, which removes
secret assignments, tokens, authorization headers, URLs, paths and long
random strings. A failed testing deploy's reason is on the plan as
`last_failed_error_code` and `last_failed_error_summary`, so the admin
need not read the deploy operation, whose status read needs the grant that
starts a deploy. The summary is structured: the code's fixed description, step
statuses, validated key names and attempt, with no provider text (see
[records](records.md#reconciler)). Text fields are cut at 400 characters,
except the summary, which keeps up to 1,500 so a long key list comes back
whole.

## Pull request feedback

The reconciler says on the pull request what it did, so a product repository
needs no workflow to report previews or testing deploys.

- **Preview:** one comment on the PR, marked `<!-- launchplane-reconcile-preview -->`
  and edited in place: waiting for a verified build of the head commit, ready
  (with the preview URL), retired, or failed with a short, redacted reason
  (`cleanup_failed` when a destroy failed). Closing a PR before its preview
  build arrives removes its pending comment and records terminal cleared feedback;
  a closed PR without feedback history posts nothing. Other plans that change
  nothing, are deferred, or are held for another driver say nothing.
  A completed failed Build for the exact head is recorded as a preview failure,
  with its run ID, rather than an ordinary build wait. A retry waiting on another
  build retains that failure in the existing feedback until a current-head
  preview is ready. An unfinished run or a run from another repository does not
  establish a failed build.
  Retention reads the original feedback record, keeping its failed revision and
  reason through temporary source-read errors, recovery holds and interrupted
  cleanup. A successful cleanup is not a published preview. Failed delivery can
  retry from that same record; unavailable or mismatched history stays failed.
- **Testing:** one comment on the PR GitHub merged as the desired commit
  (`merge_commit_sha` equals it), marked `<!-- launchplane-reconcile-testing -->`:
  the deploy is queued, the testing lane runs it, it is waiting because the
  lane is held for staff testing (with the hold's reason), or it failed three
  times. A commit that no PR was merged as (a direct push) is announced
  nowhere.
- **Identity:** the comment is posted with the product repository's
  merge-train GitHub App, the same App the build-provenance token comes from.
  Each post mints a token for that one repository with only Pull requests
  write and Contents read, a subset of what the train's own token has, so the
  App needs no new permission. No App, key, or matching repository id means
  nothing is posted; there is no fallback to another token.
- **Recording:** posting never changes, fails, or rolls back the reconcile.
  The plan keeps the outcome as `pr_feedback`: the status, PR number, the
  body's `sha256`, `delivery_status` (`delivered`, `skipped` or `failed`),
  the comment action and id, and any error. A preview's feedback is also
  written as a preview PR feedback record, so it shows where the feedback
  route's records do, and a failed delivery alerts through the product's
  preview feedback notification policy.
- **No churn:** a reconcile whose comment would be the same as the one it last
  delivered posts nothing, so the half-hourly sweep doesn't rewrite comments.
  An event-driven testing replacement on Launchplane's reconcile grant and
  product reconcile scope atomically requests its next reconcile when the
  worker commits a passed, failed or cancelled operation. A "queued" comment
  therefore advances on the next worker pass
  rather than waiting for the half-hourly sweep. The reconcile still verifies
  the build and running release, honors staff holds and unknown provider
  outcomes, and preserves the failed-attempt budget. Nonterminal checkpoints
  and refused lease writes do not request a reconcile. If the request cannot
  be saved, the completion transaction rolls back and existing lease recovery
  governs the operation; it cannot leave a terminal result without its wake.

- **Client review:** when the PR carries the product Client's review label and
  the preview is ready, the comment mentions the Client with the link to record
  Accept or Request changes, as the preview feedback route does; with no Client
  set it says an admin needs to set one. The link's origin is Launchplane's
  own bootstrap `LAUNCHPLANE_PUBLIC_URL`, the setting the human session
  manager's public origin comes from, which the workers share with the service.
  Without it (or with an invalid one) the comment has no mention, the reconcile
  is unaffected, and `pr_feedback.owner_review` says why (`no_public_origin` or
  `invalid_public_origin`; otherwise `mentioned` or `owner_not_set`).
  Before the comment is written, the reconciler writes the
  `launchplane/owner-review` status with the preview context's feedback
  credential (the merge-train App cannot write statuses), carrying an acceptance
  across a base-only merge train refresh when it qualifies (see
  [carried acceptance](owner-acceptance.md#carried-acceptance)). When the head
  is accepted, the comment says so without mentioning the Client, and
  `pr_feedback.owner_review` is `accepted`.
- **Missing preview settings:** a preview refused because its runtime
  environment is incomplete names the missing keys (names only, never values)
  on the plan as `missing_keys`, in the request's error, and in the PR comment.

## Forward build changes

Testing and preview selection, stable deploys (including Client promotions,
native VeriReel deploys and generic-web recovery retries), the ship executor,
and preview applies check the requested build against the lane's current
recorded build before provider effects. A different commit must be a proven
descendant, or diverged history with verified provenance proving a newer
artifact. This permits an explicit deploy after a history rewrite and a
preview following a rebased PR head.
An ancestor is always refused. Changing an image at the same commit requires
newer build provenance; legacy preview records can use a verified build that
started after the serving generation was requested. Historical preview build
verification must match the exact recorded image; desired preview builds
still have to match the current PR head. Missing ordering evidence is a refusal, not permission
to replace the lane. Existing explicit rollback operations, including pinned
failed-release recovery and the release drill, retain their rollback authority.
Requests cannot supply a rollback exception to a deploy or preview apply.

The supported forward path is a verified descendant build, or a same-commit
or diverged-history build whose provenance proves it is newer. Generic-web
requests must bind their source to the verified uploaded image. A provider
tag must be the full source-SHA tag or a tag declared in that build's manifest;
the immutable image digest remains the artifact identity. An intentional backward change
uses the existing rollback operation and its own authority. Refusals remain in
the reconcile plan or failed deployment/operation record. Stable-lane profile
repair edits routing metadata and does not deploy an image.

Generic-web deploy records retain verified build provenance with the exact
image/source pair, so later promotion or a release drill does not depend on
the uploaded manifest still being available on GitHub. Rollbacks carry that
proof forward. For older builds without provenance, the earliest successful
deployment of the same image/source is the observation bound; a rollback's
new timestamp does not make that old artifact younger. A legacy lane with no
usable bound still requires a newly built verified artifact. Native VeriReel
preview refreshes, including the driver extension, enforce the preview guard
inside refresh serialization. Existing previews need their configured product
profile to resolve source authority; product onboarding/profile records supply
that supported configuration path.

Testing searches up to 20 pages of build runs and first-parent
history to find its running build. It selects successful runs locally rather
than relying on GitHub's status filter, whose listing can omit a completed
successful run. Exact-run provenance verification still precedes selection.
An omitted running run or commit still
holds selection with the observed counts. For a recorded generic-web baseline
predating contract Build adoption, a complete run inventory without a successful Build
reports `no_verified_build`: there is no candidate to verify or deploy, and no
commit-history search was attempted. If the running build is beyond
those bounds, or its history was rewritten, the supported service
deploy/target-replacement operation can request an exact verified newer build;
it still checks source and artifact order before
effects. A source read outage before effects retains refusal evidence and
allows another attempt, without consuming the testing failure budget or
stopping an accepted Client release. Odoo operations wait before retrying,
with exponential delays from 30 seconds to 30 minutes, so a source outage
does not starve work on other lanes, including their rollbacks. Operations on
the same lane remain serialized; an authorized pending-operation cancellation
is the existing way to free that lane. Missing configured read authority
is a terminal refusal. Direct preview source-read failures can retry with the
same idempotency key; each refusal still gets a failed deployment record.
Preview refusals retain the serving generation and remain visible in the
operation response or reconcile plan. Generic-web preview checks include a
failed active generation because it may already have changed a provider app.

This guards code order, not database reversibility. An Odoo rollback preserves
the existing database and runs post-deploy module work; it does not undo schema
or data migrations. Backup, restore and release gates retain their own rules.

## Staff-testing hold

Once site staff test on a testing lane, a merge must not deploy mid-session.
An admin holds the lane, and lifts the hold when staff are done.
When inviting staff or a Client to test, the inviting admin sets the lane's
staff-testing hold as part of the invitation and lifts it when their testing
finishes. Recent sign-ins and session activity do not set a hold.

- The hold is `policies.staff_testing_hold` on the testing lane's tracked
  target record: a reason, who recorded it and when. It is set and lifted only
  through `POST /v1/product-config/testing-hold/apply` (dry-run, then a
  reviewed apply; see [operations](operations.md)), never in code or config.
  Only a `testing` lane takes one.
- Reading and planning a hold checks the named product's exclusive ownership
  of the lane, independently of its deploy driver. Odoo and generic-web lanes
  use the same tracked target policy and reviewed hold/lift path.
- While it's on, the testing reconcile still works out the desired build, then
  records the plan as held with reason `staff_testing` and the hold's reason.
  It records no artifact and queues nothing. A testing lane already running the
  desired build with current input and product-qualification evidence is
  reported as `already_deployed`; an input repair still waits behind the hold.
- A deploy the reconciler queued just before the hold is cancelled by the
  worker before any provider effect. Its cancellation names the hold and the
  reconciler; it doesn't count toward the three failed attempts.
- A deploy an admin queued runs regardless: deploying during staff testing
  is that admin's call.
- Lifting the hold requests a reconcile of the product's testing target, so
  the newest verified build deploys right away rather than at the next sweep.
- Previews are unaffected.

For generic-web, the in-process testing reconciler reads the hold before
entering deployment/recovery and again after acquiring its target execution
lock. It does not start a new provider operation while held. The hold does not
cancel an executor already performing effects,
drain queued provider jobs, disable provider schedules, stop containers, or
settle an unknown-outcome reservation. An isolation procedure must separately
prove those effects quiescent and the actual rendered storage/ports safe;
the hold's read-back alone proves neither. Keep the hold through staging and
historical settlement. Once those gates pass, an authorized admin uses the
same reviewed lift path to request ordinary testing reconciliation.

### Generic-web testing exclusion inspection

`GET /v1/generic-web/testing/exclusion?product=P&context=C&instance=testing`
uses standing `product_environment.read` on the exact lane. It resolves the
generic-web profile and all three tracked target records, refuses shared
physical targets, production, foreign lanes and additional effect executors,
and binds the observation to their revision digest. It neither requires nor
reconstructs an original request or operation title.

The response separates the staff hold, old service execution exclusion,
provider target state, complete deployment history, global deployment queue
and target schedules. Missing, malformed, unreadable or over-bound arrays
remain unknown; any schedule or nonterminal target job keeps exclusion
unproved. Terminal untitled history can prove current job quiescence while
historical settlement remains `not_evaluated`. Container status and storage
isolation are separate gates; this read starts no container and mounts nothing.

The existing target execution lock stays held across inspection. An expired
service-owned `reconcile_required` reservation must still fence this exact
target; lease expiry alone is insufficient. Without that durable reservation,
the staff hold cannot exclude a manual deploy, so the result stays unknown.
Running or other-family reservations also remain unknown. The reconciler's
second hold read catches a worker which prepared before the hold was set.

`status=excluded` is a conditional current observation, not an authorization
or a durable new interlock. Keep the hold and unknown-outcome reservation set
through staging, preserve the bound target/profile revisions, and exclude
concurrent admin recovery, direct provider dispatch and schedule changes. The
hold covers Launchplane event reconciliation; it cannot prevent an external
provider admin. Provider inventories are point-in-time reads, not an atomic
provider snapshot. Re-read before each dependent stage and on any drift, lift,
settlement or out-of-band action. The response/digest is never recovery apply
evidence; original correlation and atomic settlement gates are unchanged.

The source-owned consumer reuses the installed `launchplane-write-action.py` helper's configuration,
same identity, safe URL transport and error projection; it accepts no token on
the command line and offers only this GET:

```bash
uv run python scripts/read-generic-web-testing-exclusion.py \
  --operator-helper /path/to/installed/launchplane/scripts/launchplane-write-action.py \
  --product PRODUCT --context CONTEXT
```

Optional `--config`, `--env-config` and `--url` follow that helper's existing
configuration contract. Unknown results and refusals exit nonzero; invalid or
wrong-lane envelopes never become clearance. Output contains codes, counts,
timestamps, revision digests and a request trace, with no provider coordinates,
hold prose, environment values, job titles or logs. This consumer requires the
maintained helper's `prepare_operator_settings`, `request_launchplane_read`,
`assert_public_safe_shape` and `emit_http_error_payload` functions; missing
support stays unavailable. Qualification runs from landed source after service
deployment, under the consumer issue's authority.

## Bounded work

A PR author controls that PR's build, so its uploads are untrusted input.

- The manifest archive download stops at 2 MiB.
- The unpacked manifest is read with a 2 MiB cap, so a compression bomb
  fails without being expanded.
- One worker handles one reconcile at a time per product.
- A target whose reconcile fails is retried with backoff and stays visible
  as failing.
- A completed reconcile requested again while running returns to the queue at
  its completion time. Deferred busy lanes therefore yield to other waiting
  targets while preserving their next pass and latest plan.

## Who the work runs as

Launchplane needs no caller grant for the work it starts from source-control
events (DIRECTION.md). Every other queued deploy still carries a caller
identity with a matching policy rule, re-checked before it runs.

Operations the reconciler starts carry the `launchplane_reconcile` grant
instead: caller identity type `launchplane_reconcile`, subject
`launchplane-reconciler`, and no managed rule or policy fields. Only
`control_plane/launchplane_reconcile_authorization.py` builds it, called from
the reconciler. It is stored only on the stable target replacement of a
product's own testing lane, the one operation it queues for later.

A preview apply or destroy, and a generic-web testing deploy, run in-process,
so they carry no grant: the reconciler checks directly that the destination is
the product's own preview, in its preview context, or a generic-web product's
own `testing` lane (never `prod`), before it runs.

No request can supply it: route payloads forbid unknown fields, no request or
response schema carries a durable authorization, and each route builds its
authorization from the verified caller. Before the testing replacement runs,
the worker re-reads the product profile and accepts the grant only for that
product's testing lane in the recorded context; any other operation kind,
instance, context, or product fails closed. The grant does not
replace Director approval at a stop boundary, a Client's release approval,
or a backup gate.

## Catch-up sweep

Every 30 minutes the worker requests a reconcile of each mapped active product's
configured testing target, existing previews needing lifecycle work, retained
preview reservations, and open pull requests, drafts included. Open-PR discovery
uses bounded paginated Delivery App `repository_read` requests independently of
testing lanes, preview enablement, and preview context. Its existing installation,
tracked repository inventory and managed credential binding must be available;
an unavailable read is reported and retried on the next sweep, without another
identity or a new grant.

Discovery runs on one background thread, so slow repository or provider reads
cannot delay the worker's operation and reconcile polls. An unfinished sweep
prevents another sweep from starting, and shutdown joins the admitted sweep
before closing the record store. The interval and target coalescing are unchanged.

A PR without configured previews and without existing preview lifecycle work or
retained reservations takes a PR-only reconcile path. It rereads the PR's state
and refreshes Client review without build-provenance credentials, provider planning,
or runtime creation. Existing preview and reservation recovery keeps its normal
path even when previews are disabled. A failed check write remains best-effort;
the next open-PR sweep reopens the same reconcile row and retries publication.
No new event, preview comment or retry ledger is required. Closed-PR cleanup
suppresses current review projection, decision-base binding, acceptance carry and
retired-check maintenance. Already-requested saved Client feedback can still be
delivered through **Retry delivery** after closure or merge; cleanup may also
retry it when it invokes the publisher. Reconciling is idempotent, so a missed
or out-of-order event is corrected by the same path on a later sweep.

For PRs with no live preview, the sweep also revisits recorded pending feedback
and failed cleared-feedback delivery. It reads the PR through the normal reconcile
path before clearing anything; a refused read never proves the PR is closed.
Unresolved reads or terminal clear deliveries stop automatic recovery at
`PREVIEW_FEEDBACK_RECOVERY_MAX_FAILED_ATTEMPTS` in
[`product_reconcile.py`](../control_plane/product_reconcile.py), recorded as `feedback_recovery_failed_attempts` and
`feedback_recovery_stop_reason` on the plan; supported reconciliation or remediation
is required after exhaustion.
The first successfully observed close gets a fresh cleanup budget, so read failures
while open do not consume it. Further read failures retain that budget until the
feedback is delivered or the PR is observed open again. An unreadable history skips
only that product's supplemental recovery, leaving other sweep targets eligible.
Successful delivery leaves the recovery set; a new event can retry an exhausted
target with a fresh budget bound to its persisted delivery ID; duplicate deliveries
do not refill it. Open PRs waiting for a build retain normal sweep coverage. Failed feedback
and legacy entries without a status remain visible for supported observation rather
than being assumed pending. A destroyed preview in the product's preview context
also makes its failed feedback eligible for the existing bounded recovery. The
reconcile rereads the PR before clearing a stale failure; qualified retired
failed-feedback reads and unknown PR states use the same bound, and a confirmed
closed PR leaves this recovery set. Apply, destroy and held-operation failures do
not spend this retirement recovery budget. Retirement classification runs only on
failed-result paths;
unavailable metadata leaves the original failure intact. This lets a supported
teardown settle Product Ops without another source-control event. Teardown-pending
records do not qualify a failed preview as retired. Destroyed and teardown-pending
preview records do not hide stale pending feedback; their reconciliation remains
a no-op. Previews still requiring lifecycle work retain their existing sweep
coverage and retry rules.

## Odoo call-in retirement

Odoo builds, previews and testing deploy from Build events. The Odoo publish
and build-input routes, reusable publish/preview/testing workflows and their
workflow request client are removed. CM website's accepted release/drill proof
allows its three legacy release callers to be removed too. The shared
request-notice and PR-feedback wrappers remain while generic-web products use
them. Data and access retirement require their own exact reviewed disposition;
source deletion is not evidence that those records are gone.

Repository identity comes from repository inventory rather than the old profile
copy. Its separate compatibility/admin surface is not retired by this change.

## Product configuration authority from source events

Source implementation: #3021. Its recorded Q252 decision requires a passing
current base/head comparison before merge and parser parity before activation
or consumer removal. Live policy application and consumer removal remain
outside that source decision; consumer workflows remain until deployed coverage
is verified.
An enrolled base branch's DB-backed merge-train policy can opt in with
`config_authority_events_enabled`. Its default is false, and omitting it
preserves historical policy digests. No checked-in product catalog or service
environment variable activates it.

For an opted-in, tracked inventory repository, the signed App receiver records
an independent scan request for PR opened/reopened/synchronize/edited, push, or
merge-group checks-requested events for that enrolled base branch, even without
a deploy profile or build.
It acknowledges after the transaction, without waiting for GitHub file reads.
Redelivery preserves the original request and deploy-target deduplication.
Base-branch pushes use an explicit nonzero before/head pair. A push creating or
updating a recorded canonical train candidate instead uses that record's
original base and completed candidate SHA. The repository, full ref and head
must match the stored candidate, including its enrolled destination branch;
the candidate need not emit a merge-group event. Unrecorded train refs,
construction refs, deletions, tags and unrelated feature pushes request no scan.

The existing operation worker leases each delivery and rereads repository
identity. PRs use the API's current explicit base/head pair; push and merge-group
use the signed event's explicit pair, confirmed as commits through the API.
Two complete immutable Git trees supply the changed paths, rather than GitHub
compare's merge-base diff. Verified blob bytes feed the same scanner and
`product-repo` gate as the CLI. Inherited findings, file classifications,
symlink handling, and reported coverage gaps retain that scanner's behavior.
Dirty checkouts, workflow instructions, and product executables are never inputs.
A source read, identity mismatch, corrupt blob, truncated tree, or exceeded scan
budget refuses verification. Scans have a four-minute read budget under a
ten-minute lease; an expired lease is recovered and its older attempt cannot
publish a check or stored result. Publication holds the database delivery fence
through the provider write and completion; different deliveries for one
repository are serialized. A separate scan thread is admitted after each deploy
or reconcile poll, including polls that completed work; a slow source read does
not hold up newly queued operations. With no branch opted in, polling skips the
scan table. The source migration adds a PostgreSQL index on scan state and receipt
time for enabled queue reads.

PR, recorded-candidate and merge-group results use the existing checks-only
App's `launchplane/config-authority/current-comparison/<encoded-base-branch>`
context. This one context can be required for both source PRs and native train
candidates. Ordinary base-branch push results keep their separate
`launchplane/config-authority/push/<encoded-base-branch>` context. Every result's
external identity binds repository ID, event, branch and exact base/head pair.
A failed gate produces failure. An unavailable scan
projects in-progress while a retry is pending, then failure on exhaustion;
these checks are not excluded from normal check readiness as advisory governance
projections are. A missing projection credential/permission or failed projection
is stored as unavailable, with the scan outcome preserved separately. No token
fallback or access grant is created. Source reads use the repository's existing
train App with a contents/pull-requests read token (a subset of the train's
existing permissions); projection uses the existing
checks-only identity. Both installations and managed-key bindings need to be
verified before activation. Q252 authorizes preparing the transition, not
applying its live policy or creating a grant.

An authorized inventory reader can retrieve a delivery's request, queue/lease
state, commit pair, redacted gate findings, coverage gaps, hashes and projection
receipt through `GET /v1/repository-inventory?repository_id=<id>&delivery_id=<id>`.
The delivery must belong to that repository. Literal configuration values and
file contents are absent. A rejected gate stays failed. Unavailable source or
projection evidence makes up to three attempts with backoff (30 then 60 seconds); native
signed redelivery can retry an exhausted unavailable scan without repeating its
deploy targets. Summaries stay within the check API's size limit, with full
evidence in the reader and its delivery ID in the summary. Interrupted workers recover through their expired lease.

Before removing the RepairShopr, VeriReel or SellYourOutboard workflow, verify
runtime activation, event subscriptions, source reads and check projection for
that product, and account for any required-check change. Source fixture parity
and read-only scans of their commits demonstrate scanner coverage; they do not
prove deployed activation or authorize any live change.

The queue itself does not create a GitHub check. For opted-in branches, PR
selection, candidate observation and final admission independently require a
completed success from the configured checks App for the current comparison.
Missing, queued, unavailable, neutral, mismatched or untrusted evidence cannot
pass. Retargeted and stale source contexts do not poison another comparison or
stand in for its proof; other technical checks remain enforced. Historical
event-specific receipts may satisfy the service only when their exact identity
matches. Native candidate head-check reuse is disabled for opted-in branches:
an equal tree does not prove the candidate's commit pair.

The runtime and CI interpreter support Python 3.14 consumer syntax. Immutable
fixtures prove safe multiple-exception syntax passes without a coverage gap
while new configuration authority still fails. The route preparation cache
explicitly substitutes callable bindings: Python's deepcopy atomic-function
path cannot carry another application's authentication or storage closures.
These source tests do not prove the deployed interpreter or activation.

Prepare an additive offline transition from current required-check metadata:

```sh
uv run launchplane service plan-config-authority-transition \
  --base-branch <enrolled-branch> --required-checks-file <private-checks.json> \
  --checks-app-id <verified-configured-checks-app-id>
```

The supplied JSON is a list of `context`/`app_id` identities read from current
branch protection. The planner makes no provider calls, preserves every
existing required check and proposes only the branch's current-comparison
context bound to the supplied App. Without a verified App ID, omit that option:
the plan reports blocked and proposes no applicable policy. Do not substitute
the Actions App or the train App for the configured checks publisher. Effective
rulesets must also be read before any authorized apply; a classic-protection
snapshot alone cannot prove the entire policy. Refresh snapshots and supported
service policy-import dry runs against the active digest before activation.
No plan removes a consumer or changes live policy. Deployed proof must include
a delayed scan, current base movement, candidate push and retarget, not only a
completed pass.

Source reads share the train App installation's rate budget. The four-minute
budget limits source reads, and the blob cache avoids repeats within an attempt.
Repeated large change sets or retries can still consume that shared allowance. Rate admission,
large-change coverage and interrupted-process resource behavior need operational
qualification before broad activation; this source proof does not establish them.

### Stranded Odoo testing replacements

Launchplane's existing stable-operation worker inspects stranded replacements
from its own event reconciler. Recovery applies only to testing,
`recreate-in-place`, existing-data or upstream-restore attempts with the service
reconcile grant.
Production, Client releases and caller-started operations keep their existing
recovery rules.
Those other manual cancellation routes trust the authorized caller's external
provider attestation; timestamp validation alone is not service-owned inspection
or proof that an external executor has stopped.

Manual cancellation of a held service-owned testing replacement returns
`409 service_testing_recovery_required`. A caller's timestamped provider
attestation cannot substitute for the worker's execution exclusion and
original-effect proof. Storage also refuses cancellation of these held records
without the expected original record used by service recovery. Pending
operations remain cancellable before execution, and terminal cancellations
remain idempotent.

To continue, read the operation GET's recovery classification. The existing
stable-operation worker performs recovery when it can gather fresh proof under
the execution lock; no manual safe-release assertion is needed. When original
proof is missing, use the supported [isolated testing-generation
replacement](disposable-lanes.md#fresh-odoo-testing-replacement-resources) with its
captured old-target custody and current isolation evidence. This records
supersession rather than asserting that old effects were safe. Until either
path's prerequisites are met, the old operation remains fenced. These paths do
not require a new cancellation grant or an alternate workflow identity.

An incomplete fresh generation whose legacy authority preimage is missing can
first enter [retained generation custody](disposable-lanes.md#retire-an-incomplete-legacy-generation-into-custody).
That reviewed database-only step leaves the operation held and its unknown
history intact. Automatic recovery cannot cancel or retry it; the ordinary
isolated successor preparation and supersession must finish before another
generation can run.

The worker holds an operation execution lock through provider effects and local
publication. Each provider mutation first records a value-free dispatch intent
on the operation's `recovery_journal`; acknowledgement, target identity, schedule
IDs and unique deployment titles bind subsequent inspection to that attempt.
Every further mutation checks the live lease, generation, execution lock and
service authority. A publication intent stays uncertain until the normal
terminal commit, so recovery cannot race a surviving worker's inventory write.

With the worker excluded, recovery reads the current provider after the fence.
It requires an unchanged product/target binding, acknowledged known effects,
an exact terminal deployment for each deploy title, and terminal schedule
histories with disabled schedules. Unknown endpoints, missing references,
incomplete responses, running jobs or changed authority leave the lane fenced.
A timeout never means that an effect did not happen. Legacy attempts without a
journal, including attempts started before this capability, remain fenced;
provider idleness or a newer runtime identity cannot replace their missing proof.

For a legacy attempt, the operation status read also inspects independently
retained deployment candidates for the original requested artifact and commit
within the attempt's running interval. Storage filters by that original build
before applying the bounded inventory limit, so unrelated lane history cannot
hide the attempt. A truncated inventory for the same build still refuses
inspection. A unique candidate supplies the provider
target for read-only deployment and data-workflow schedule history inspection;
ambiguous, truncated or changed evidence is reported as unavailable. The fixed
error description reports these observations without exposing provider
coordinates. The schedule inspection bound applies to the lane's matching
data-workflow schedules after validating the server's complete schedule list;
unrelated schedules do not consume it. Current schedule names identify observation
candidates only: missing dispatch acknowledgements and historical data-effect
attribution remain unknown.
When the candidate's post-deploy evidence retains a schedule ID and deployment
ID, inspection reads that exact schedule and run independently of mutable names.
It reports the run, complete returned schedule history and timer state, without
exposing references. Missing references in the retained evidence stay unknown or
unavailable; unmatched runs stay unknown. A failed provider read, including a
deleted schedule, makes the whole inspection unavailable. A recorded terminal run
does not enumerate every original
data effect; the operation still lacks complete dispatch proof. The retained
deployment candidate set is rechecked after provider reads to detect changed
evidence or newly ambiguous attribution.
This inspection never creates a journal or enables cancellation or a fresh deploy.

The existing target-replacement operation GET also returns a value-free
`recovery` classification under scoped `operations.read`. It reports persisted
journal presence or absence, attempt/binding agreement, effect acknowledgement,
provider inspection and an eligibility/refusal code. It excludes journal-aware
execution workers and rechecks the operation and binding after inspection. A
pre-journal executor never acquired that lock; its quiescence needs independent
evidence. Missing journal
means unknown historical effects, never an absent provider dispatch. The read
does not cancel, publish an attestation, queue reconciliation or change incidents;
`safe_to_release` remains false even when the read observes eligibility. Raw
references, target coordinates and authorization stay inside the service. For
held testing operations its fixed `error_description` also carries the recovery
reason, journal state and effect classification so the maintained bounded
operation-read helper preserves the diagnosis while omitting the structured
extension. Recovery still gathers and checks its own fresh proof before action.
The classification has a closed typed response schema. Live inspection on a
status read is bounded to a 15-second budget, with at most five seconds per
provider call; timeout and lock contention report refusal. Contention does not
assert that the competing lock belongs to a surviving worker. A read-time
quiescent observation remains evidence, not release permission.

A journaled compose deploy whose reply was lost is settled by its own unique
deployment title: recovery requires exactly one terminal deployment with that
title in a complete terminal history, the same proof an acknowledged deploy
needs, and no queued or running job for the target in Dokploy's queue. A
lost `compose.update` reply is settled the same way without a title, once it
was dispatched at least ten minutes earlier: that call only writes
configuration and starts nothing, and the next attempt computes and writes the
configuration it deploys with, as it would after an acknowledged write that was
followed by a failure. A lost schedule trigger is settled only by the
one run it started. Every other unacknowledged effect, including other
configuration writes and an untitled deploy, keeps the fence held.

Only a proved-quiescent attempt is cancelled with the existing timestamped
`safe_to_release=true` attestation. The observed references are persisted beside
that attestation, and storage rechecks the original operation and product/target
fingerprint under locks before releasing it. The existing testing reconciler is
then woken to choose a bounded fresh attempt; recovery never replays an effect,
rewrites expected identity, or treats cancellation as a successful deployment.
Unresolved service-owned testing fences are monitored as `launchplane-deploy-fence`
provider incidents on the ordinary products/environment incident surfaces. The
monitor resolves that provider occurrence after recovery; runtime identity and
health incidents still require their normal passing observations.
