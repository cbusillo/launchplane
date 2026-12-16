---
title: Client release review
---

## First accepted Odoo release

An Odoo product's first accepted release can initialize its original empty
production target through the existing release worker and replacement executor.
It requires exclusive ownership, unused/resettable storage, no Live use or
upstream custody, and current target/runtime/secret-binding evidence. The
checklist records production as `state: absent`, binds those initial facts and
recovery inputs, and reviews the complete initial version, its pinned product
and shared sources, image, runtime setup and Client test notes. It does not
compare source history against an invented predecessor. Missing provenance or
initial test notes still blocks acceptance. The
service performs no provider read while rendering the checklist.
Absence here means no production release is recorded; physical absence is
proved inside the accepted operation before initialization.

A prelaunch Odoo product's Client is asked through the same release request and
invitation as a live product's, so its first release can be accepted while it
stays prelaunch. Read `GET /v1/release-review?product=P`, then prepare the whole-version test notes
on the existing `POST /v1/release-review/requests` route with
`initial_version_test_notes` and the returned `checklist_digest`. This records
the notes against the exact initial input hash and returns a new checklist
digest. Client acceptance on `POST /v1/release-review/decisions` must use that
new digest. Repeating the identical original request returns the prepared
review; changed notes or changed facts need a fresh read. Preparing notes is
not a Client decision. Under an existing `director_standing` setting, the
recorded request starts the same gated release using that standing acceptance;
the request page says so before submission. No setting is enabled by this path.

Acceptance starts the ordinary infrastructure snapshot and PBS capture. Before
the first deploy, a distinct original-absence recovery witness proves that the
original provider inputs and storage are still empty. It is not a logical
database backup: no original database exists. The accepted executor requalifies
the target before its first write and before dispatch, and delivers the initial
managed runtime values itself. Prior provider runtime sync, a separate setup
deploy and the prelaunch review exemption are unnecessary. The acceptance
supplies the exact initialization intent; no prelaunch rebuild policy or
confirmation is needed for this qualified accepted-release branch. Other
replacement callers keep their existing requirements.

The recovery pin means no production version was serving. Automatic recovery and
the first release's rollback drill stop only that release's web container and
disable its restart policy. They retain the database, idle script runner,
volumes, provider configuration and historical release records. The current
inventory records no serving artifact, with a stopped/retained witness and
original-operation custody. This restores absence of service, not empty storage.
A timeout, foreign deployment, changed placement, incomplete witness or
concurrent inventory write retains the original operation for reconciliation
rather than replaying it or deleting data.

A release onto absent production always runs this drill, including the first
release after a prelaunch reset; the once-per-product drill rule applies only to
later releases. The drill then takes its second infrastructure capture and a real logical
database/filestore backup against the retained stopped web container and running
script runner. If the stopped web container is gone, the backup still runs: the
stack is first proved again, before and after the capture, to hold only the
witnessed containers of owned deployments with their recorded images, the
witnessed volumes, and no other web or writer. Any other state refuses. It
promotes the same accepted candidate in existing-data mode. With no serving
artifact recorded, its build-order check compares with the build this release's
own passing promote-1 deployment served, so only that exact artifact and image
pass; any other build is checked against the stopped lane as before.
The backup directory must already be recorded in DB-backed runtime settings and
is bound in the initial checklist, so backup and restore resolve the same root.
No extra provider sync is needed. Only a currently qualified,
physically empty original state can use an absence witness. Later data-bearing
backup gates remain ordinary verified captures.

A conclusive deploy failure before a stack exists may retain only the original
executor's exact configuration files. A later accepted initial release proves
their rendered-file hashes, exclusive ownership, terminal provider history and physically
empty storage again. Any retained database content or unowned file refuses that
empty route. A recovered stack with data takes the ordinary logical backup and
uses existing-data mode, including across subsequent initial acceptances.
The private cached-source reader records the generated compose and environment
hashes after the original deployment, since provider rendering can add environment
fields. It returns no environment values. Missing or changed rendered receipts
refuse configuration-only reuse and retain the original operation for reconciliation.

Service routes and acceptance/standing-Director settings are unchanged. Direct
target replacement Apply cannot substitute for first-release acceptance. A failed
initial release preserves its newly created data and original operation; this
path authorizes no deletion, unreviewed deploy or blind retry of uncertain
effects.

The inverse never delivers edited runtime inputs. It can stop the original
owned web after a settings or managed-binding edit, using the immutable recovery
pin and current custody, placement, use, data and Live checks. Forward capture,
initialization and repromotion still require the exact accepted fingerprint.
Changed protected facts retain the hold; changed forward inputs need fresh
review and acceptance.

### Resetting a never-live production lane

A production lane still holding a starter from before Launchplane released it
is not an original absence, so this branch cannot start. `POST
/v1/odoo-production-reset` empties it. The signed-in administrator or the
Director agent runs a dry run, then within five minutes applies its
`plan_sha256` and `observed_at` as `reviewed_plan_sha256` and
`reviewed_observed_at`, with an `Idempotency-Key`. The reset refuses a lane
that is Live or not recorded `prelaunch`, whose data authority is not
`resettable` with `empty` rebuilds allowed, that is protected (staff hold,
recorded use, only-copy data, shared resources or ownership), or that an
release, promotion, capture or production operation that has not finished
cleanly (a failed or stopped one may still need reconciliation, unless its only
failure was followed by a passing automatic recovery) still owns.
The product's `production_use` record is the one authority: while it is
`prelaunch`, the lane can be reset even after an accepted release, and once a
release records it `live` the reset refuses. Finished operation history stays.
The reset retires the lane's backup records with the others, and the first
release then does not count a passed capture that no release decision started
(such as one taken to prove the backup path before a first release) as custody
of the lane. It refuses storage
that another project uses, labels or binds into, containers that write outside
the lane's own volumes and project directory, a Swarm stack, Dokploy mounts, a
running provider deployment, and a lane the first release would refuse for its
backup root or plaintext credentials.

Apply turns automatic deployment off, removes the lane's project containers,
volumes, networks and project directory on its server, clears the Compose
environment and source and removes the finished provider deployment history,
rechecking the lane's protections before each step. One transaction then
deletes the lane's production deployment, promotion, backup-gate,
release-tuple and inventory records and keeps them, with the reason and caller,
in the reset's receipt, which is the apply response and its replay. A lane that
changed after review refuses before any effect. Every step converges, so a
fresh dry run and apply finish a partial reset. The target, its domains and
schedules, and runtime settings stay. A dry run on an emptied lane runs the
first release's own storage qualification and absent-production check and
reports `empty_proved`.

## Recorded source inputs

Odoo release review lists addon, base-image and build-tool commit ranges from
both lanes' artifact provenance. Each repository range appears once, with the
merged PRs and their Client test notes, including engineering-only notes.
Repository discovery and merge holds use all recorded inputs independently of
whether another input has complete provenance. There is no repository catalog.

Missing, ambiguous or unpinned source evidence appears as UNKNOWN and blocks
Client acceptance while known ranges remain visible. An added, removed or
repository-replaced input is covered when every product PR in the release range
that changed `workspace.toml` or `artifact-inputs.toml` has valid Client test
notes and either the Client's latest accepted decision for its exact head or,
unless that latest decision is something other than acceptance, engineering-only
notes and the merge train's recorded admission and landing of that exact head.
Only exact-head acceptance is shown as the Client having accepted the preview. The checklist lists the transitions
with those PRs. Otherwise the existing blocker remains;
ordinary release acceptance cannot waive missing coverage. Changed floating
selectors still need review coverage. Replacing a floating selector
with an immutable addon pin uses the same verified source range and Client notes;
a missing selector does not remove the exact addon source or its review coverage.
Missing or invalid addon evidence and incomplete shared ranges still block.
Existing release identities and saved decisions keep their serialized shape; a newly compiled checklist binds
its additional source ranges and notes to the exact acceptance.

When a verified source input was removed and lacks per-PR coverage, Launchplane
looks for a product issue whose body names the current candidate's artifact ID
in backticks. The repository owner or trusted automation must have opened it.
A `Director decision` comment on that issue must come from GitHub App
automation trusted by the repository's merge policy and state that removal of
the named input is intended. For example, it can begin
with `Director decision: Remove` followed by the input in backticks and a period.
An addon can use its full repository or its unambiguous short name. Launchplane
keeps the input and comment URL in the checklist, bound to its digest. The
ordinary release request still cites the decision to request the release.

## Generic-web production settings

The reviewed generic-web candidate includes the production lane's non-secret
runtime settings and removal intent, alongside its artifact and source commit.
Changing only those settings requires a new exact-checklist acceptance. Global
platform configuration, other lanes and managed secret values are excluded.
The release page and release record identify the settings being shipped.

The existing promotion delivers the accepted snapshot through the verified
backup and deployment gates, then checks production health and runtime identity.
Settings changes during the backup wait refuse the first forward effect. No
product build input, workflow, grant or direct production runtime sync is added.

Deployment records retain the reviewed snapshot in `runtime_source`. Each new
release captures its predecessor's setting values or absences in that new record,
without rewriting the predecessor. Known accepted settings take precedence over
provider drift. Recovery reads that pinned baseline with its artifact, including
removed values and newly added keys that must disappear. A rollback without
retained settings for the current release's keys refuses before deployment. The release drill uses the promotion's pinned
predecessor and reapplies the same accepted snapshot after its second backup.

Dokploy application and Compose targets both save and read back the snapshot
before deployment. Production retains existing provider substitutions; testing's
stricter input checks remain unchanged. Ordinary production redeploys retain and
redeliver their recorded release settings, rather than applying staged changes.
That also returns drift from a direct runtime sync to the reviewed values.
Keys now owned by effective managed secret bindings stay on the secret delivery
path during deploy, rollback and recovery. Historical release evidence stays
unchanged; this settings path neither reads secret versions nor activates them.
Legacy production inventories can still identify their artifact without a linked
deployment record. Their settings remain unrecorded; a settings-bearing forward
deployment still requires its exact predecessor and rollback evidence before effects.
Rejected snapshot values are omitted from validation and deployment error messages.
Two-slot lanes and incomplete native production-recipient releases keep their
separate qualified settings authority. A native recipient's render, publication
and inverse bind its configuration through the entire accepted rollback drill;
the old published target's settings do not enter that candidate. Once every
required step of its exact native release passes, future ordinary settings work
can use the existing request and acceptance path, including the same artifact.
The original native decision's receipts and recovery keep their native adapter.

Automatically starting the first settings release on a legacy
Director-standing product needs an
explicit existing release request (`POST /v1/release-review/requests`) bound to
that exact checklist. Deploying this source capability alone therefore starts no
legacy settings activation, including one bundled with new code. The product's owning session records that
request, and existing standing acceptance starts the gated release. No extra
profile switch or grant is needed. Client invitations remain disabled for
Director-standing products.

An Odoo testing copy published by a native rebuild must match its ordinary
testing release tuple before candidate review, website-settings preparation or
promotion source selection. A different served artifact or unavailable native
publication/custody refuses that selection. The supported next ordinary ship
retains the copy's data, applies its normal overrides and records the matching
tuple. This check neither mints a tuple nor changes acceptance. Legacy lanes
retain their existing qualification path.

## Completed release records

Decision posts carry the recorded actor, acceptance source, saved action, exact release identities
and checklist digest. Launchplane retains the complete checklist with the
decision rather than copying every test note into GitHub. The release worker
recovers a missing publication receipt for the newest eligible saved acceptance
through the same publication path; it never records a replacement acceptance.
It checks the current release identities before publishing a recovered receipt.
Settings preparation and readback blockers mark the checklist
incomplete and refuse acceptance before a decision is saved.

The notification worker posts a short outcome on each saved release record and
closes its issue once the release's persisted operations have passed, failed or
been cancelled. The outcome distinguishes a successful rejection rollback from a released
version or a failed forward release, including one whose automatic recovery
restored the previous version. Pending, running and reconciliation-required operations
keep the record open. This also settles older completed releases after a worker
restart or deployment, independently of the current lane versions or invitation.
Stopped outcomes name each failed or cancelled step and reuse its recorded,
redacted failure reason. They separately report the version currently recorded
in production, identifying the reviewed, previous or another version by commit.
Unavailable reasons or production evidence are stated explicitly; a past
successful promotion is never used to infer what production runs now.
Temporary-hotfix review requests remain open for the Client to decide. A closed
candidate issue still receives a missing outcome; already-closed legacy
per-decision issues keep their historical behavior and receive no backfill notice. The saved decision and original request
remain in the same issue; the decision and outcome are comments on it. Retries
reuse the outcome receipt. Outstanding recorded operations, unknown run evidence,
an unpublished or unfinished current release intent, and pending hotfix review
keep the issue open. Superseded plans that never started do not hold it open or
receive an invented failure outcome. Current intent follows the newest saved
product decision, as it does in the release worker.

## Odoo business hours

An authorized caller selects the company through the standalone
`odoo_business_hours` section of `POST /v1/product-config/apply`. First use
`operation: inspect` in dry-run mode to read the verified prod runtime's permitted
company IDs, private labels and calendar references. That visibility scope is
not proof of every company in the database or of which company serves the
intended business. Select that company deliberately; ambiguous business identity
needs clarification before configuration. The same read works before live
activation and does not change production classification.

Then dry-run `operation: set` with explicit `company_id` and
`expected_calendar_id`, plus an existing `private_endpoint_key` when needed.
The current company-to-calendar relation must match that assertion. Apply carries
the returned `plan_digest` as `reviewed_plan_sha256`, the same reviewed request
and a stable Idempotency-Key. It needs the same caller's stored dry-run and
unchanged profile/runtime/transport authority. Read the stored policy through
`GET /v1/product-profiles/{product}`. Installed caller delivery is tracked in
[codex-skills#2538](https://github.com/cbusillo/codex-skills/issues/2538);
source capability alone does not prove that caller or deployment is available.

Only `company_id` and the optional endpoint key are stored in the profile.
`expected_calendar_id` is a configuration assertion, not calendar authority:
release reads follow that company's current `resource_calendar_id` in Odoo.
Launchplane stores no copy of the hours.
The policy applies only when that product's `production_use` is `live`.
Configure it for staff-facing Odoo products before live activation; website
products remain unselected. A reviewed `operation: clear` disables scheduling for that
product without requiring a healthy calendar read. Whole-profile POST cannot
set, change or clear the policy; an omitted field preserves the stored selection.
An explicit null is still a policy change and requires the reviewed clear operation.
Re-onboarding and explicitly acknowledged
bootstrap/recovery profile CLI upserts preserve the existing policy and refuse
concurrent profile changes. The CLI preserves profile fields outside its supported
flags, including nested image and preview settings. Its direct-DB acknowledgement
does not authorize routine shared or production mutations. Existing release holds
and exact-candidate acceptance still apply.

For a private Odoo site, `odoo_business_hours.private_endpoint_key` references
an existing active private health endpoint for the same product's prod lane.
Its HTTPS origin supplies the calendar transport; the running container and
`/launchplane/health` must match that lane's recorded runtime identity before
credentials are used. Public sites use the lane's recorded HTTPS origin and
verified provider domain binding. Reads use the runtime's existing configured
Odoo diagnostic login; this feature creates no credentials or access grants.
Missing transport, credentials, company, calendar, fixed attendance or valid
bounded evidence holds the release with a public-safe reason.

The fixed company calendar supplies its timezone, weekly or alternating-week
attendance, and company-wide calendar leave. A business day includes meal
breaks between its first and last attendance. Optional resource-specific
attendance is discovered through Odoo field metadata and excluded; base Odoo 19
needs no such addon field. Personal leave does not close
the company. Flexible or duration-based calendars cannot establish closing
and hold the release. Reads are bounded to 128 rows per source and a 15-day
horizon; truncation or no proved closing window also holds. DST fallback spans
both folds; a boundary in a nonexistent local time holds rather than guessing.
Calendar authority and alternating-week semantics come from
[Odoo's resource calendar](https://github.com/odoo/odoo/blob/19.0/addons/resource/models/resource_calendar.py)
and [attendance model](https://github.com/odoo/odoo/blob/19.0/addons/resource/models/resource_calendar_attendance.py).

Acceptance remains bound to its exact checklist while the worker waits. The
release page shows the reason and next closing time in the calendar's timezone.
Closing is a forecast from a current read, not a stored timetable: the existing
worker polls and rechecks the calendar before queuing each forward step and
again before a promotion's first provider effect. A queued promotion whose
window closes stays pending and resumes without another acceptance. A calendar
deferral waits for the existing short read-retry delay before another claim, so
other products' ready or urgent releases can proceed. Once
production work starts, its gated release, rollback drill and recovery finish
without another timing hold. Calendar reads never admit a release or modify
Odoo records. Restarting Launchplane reads Odoo again; no in-memory timer owns
the acceptance or scheduled release.

The Client's **Accept and release now during business hours** button requires
a reason and records `release_during_business_hours` on that human's exact
acceptance. It bypasses timing only. Ordinary acceptance, the verified backup,
release holds and candidate checks remain required. The Director's existing
temporary hotfix already names the human and reason and also bypasses timing;
it retains the existing Client review and rejection rollback path. Neither
an admin approval override nor an automated identity receives new release
authority. The release decision record and published release issue retain the
urgent request and its reason.

Before a customer production promotion, Launchplane compiles the release from
the current production and testing revisions. The product's Client reviews the
testing site and the **`Client test notes`** from every merged pull request in that
commit range at `/ui/owner-review?product=<product>`. No GitHub interaction is
required to read the checklist, accept it, or request changes.

A product recorded with `public_website: none` needs no testing website URL;
every other release gate is unchanged.

For generic-web testing lanes, candidate construction reads the inventory's
referenced deployment record as well as the inventory. That record must pass
deployment, post-deploy and destination-health qualification and match the
lane, artifact, source revision, runtime identity and provider target evidence.
A copied passing inventory cannot qualify a missing, mismatched or failed
deployment. The physical recipient must also match the current provider-target
binding. A running or reconciliation-required operation on that testing recipient
refuses fresh admission, including an expired or receiptless original whose effects
remain uncertain. A hold on a different retired recipient does not disqualify a
qualified replacement. These facts are read together under the existing authority
fence; supported original observation, terminal continuation and retesting remain
available.

The accepted-release worker and direct promotion path recheck this
source evidence after backup waits and before admitting the first forward
production effect, including a recipient cutover resumed before dispatch. The final source check runs
inside the native first-effect checkpoint, serialized with testing reservation
insertion, reacquisition and current authority publication. No provider I/O runs
under that short read/checkpoint boundary.
Once that accepted production attempt starts, testing may advance to a newer
qualified build without aborting it. Acceptance and backup checks continue;
an already started gated rollback keeps its existing recovery authority.
Recipient resumption uses that original attempt's dispatch evidence. A new
repromotion must qualify its source again, regardless of older dispatch facts.
The testing lane must still name the current stored context and instance under
an applicable generic-web driver; a removed or rebound source cannot keep
using a cached inventory from its former lane.

Losing qualification before a fresh promotion's first provider effect holds
that step without changing the saved Client or Director acceptance, including
`director_standing`. Run the normal supported testing deployment and
qualification again. A qualified retest of the same accepted artifact and
revision can retry that unstarted promotion while its verified backup remains
current, unconsumed and bound to unchanged production authority. A different
release needs its own acceptance. This does not restart a failed backup or
replace expired backup evidence; the separate continuation capability is
tracked in [#4236](https://github.com/cbusillo/launchplane/issues/4236).
The source check does not impose testing qualification on production baselines
or replace Odoo's release-tuple contract.

An unpublished production recipient keeps its accepted release on the recipient
path through same-key continuation; native status explains an unarmed or different
candidate. Temporary custody refusals do not consume a backup or open a delivery
failure incident. A changed production target still stops the release and needs
new review and backup; unknown custody remains fenced. Admitted work, protective
rollback and existing publication recovery keep their original authority.

Checklist reads retry an individual GitHub GET once after a transport failure,
invalid JSON response, timeout, or HTTP 408/500/502/503/504. Authorization,
not-found, and rate-limit responses are not retried. Each failed attempt logs
the locally compiled API path without its query, HTTP status (when available),
exception type, product, attempt, and service trace; provider messages and bodies
are omitted. If the second read fails, the checklist remains unavailable with
`github_read_failed` and reload guidance. Only a saved Odoo decision supplies
its own release approval, as described below; no decision, promotion, or other
write is retried by this path.

When production and testing have the same complete recorded release identity
(artifact, source commit, shared inputs and production settings), the review returns
`no_new_release: true`, `required: false` and `approved: false`, with an empty
checklist and no approval blocker. This is not a new acceptance. The Client page
says there is no new release to accept, keeps the previous release-run evidence,
and offers no decision controls. The decision endpoint refuses an empty release
with `no_new_release`; the promotion approval gate also refuses it. An unchanged
production redeploy uses the existing direct-redeploy path. A different artifact
or shared input still needs its own exact-checklist review, even when the website
repository commit is unchanged. Live temporary hotfixes keep their saved checklist
for the Client to accept or reject after deployment.

Checklist compilation replaces links to preview hostnames (including hosts in
the product's retained preview records) and per-PR `/ui/owner-review` pages with
the fixed line `Check this on the testing site.`. It also removes instructions
to accept a Launchplane release only after internal cleanup or memory work;
the concrete testing check before such a clause remains. If no testing
instructions remain, the usual missing-notes gate still blocks the checklist.
Other notes and links remain;
the source PR body is never edited. Affected items carry `preview_era_notes: true`
in the response, and the admin/read-only view identifies their PR numbers.
The digest includes the displayed notes and this marker: sanitizing old notes
changes the digest and requires review of the displayed checklist. Unaffected
items omit the false marker, preserving historical digests. Prior preview
acceptance annotations still do not change the digest.

A merge never asks the Client to release. Docs-only changes, engineering changes,
and Client-accepted changes wait for a decided release. A differing testing
artifact is not a release decision.

`POST /v1/release-review/requests` records either a `director_request` or a
`finish_line` decision and uses the same invitation sender. It takes `product`,
`checklist_digest`, `reason`, `source` (defaults to `director_request`) and
`decision_reference`. A finish-line request cites its recorded agreement;
an agent also cites the recorded Director request when using that source.
People use the existing product-scoped `product_profile.write` permission and
session CSRF checks. Authenticated Director agents use their standing authority
for this bounded request record, with its required decision reference; other agents and workflow identities cannot open requests.
This operation records a request for review, never Client acceptance or permission
to promote.

The decision is stored in the product record's optional `release_request`
field, with its actor, reason, source, reference, time, reviewed lane versions,
checklist digest and preceding Client decision. Compare-and-write preserves
concurrent profile edits. The general profile upsert preserves an omitted
request and refuses changed request data; request provenance comes only from the
bounded request route. Full request metadata is visible to admins and Director
agents on release-review reads; the Client receives the invitation's reason.
A retry of the same reviewed release preserves the original decision and reason. The worker sends and maintains invitations only
from that saved decision. A changed checklist, lane version, repository, Client
or intervening Client decision cannot renew it. Deciding the next release uses
this same operation again; merges never record the decision themselves.

The review page's **Ask the Client now** button records a `director_request`
through this route. The invitation uses the Delivery App's existing release-record
access and keeps the reason on its **Why now:** line. It links the Client review
page and explains whether Accept starts the gated production release or records
approval while releases are held. Opening starts no release. Delivery errors ask
the admin to reload because the decision is saved and a request may already have
reached the Client; the worker can continue delivery after a restart. The control
is hidden while a temporary hotfix awaits review or production already runs the
testing version. Missing access is reported; no grant or credential is created.
The public review link uses Launchplane's bootstrap `LAUNCHPLANE_PUBLIC_URL`.

The publisher refuses incomplete or unavailable checklists, prelaunch/retired
products, standing Director acceptance and candidates with a current Client
decision. An accepted release sends no new request or reminder while it waits
on unchanged production/testing versions or has started and still awaits a step
or reconciliation. The acceptance covers its entire started run, including its
rollback drill and re-promotion. Publication rechecks the run after looking up
its destination. Once the run finishes, the worker reconciles invitations for
that released version without asking the Client again.

Each reviewed candidate has one issue in the product repository. Its body opens
with the Client's mention, what to test, the reason for the request and the
release-page link. Its identity is the complete checklist digest, including both lane versions,
source changes and reviewed settings. A later checklist gets a new issue. Re-accepting a stopped release reopens the
same candidate issue and adds its new decision as a comment. A saved decision
prevents another request for the unchanged checklist. The publisher closes an undecided predecessor with a link to the
replacement; it never reopens a shared requests thread or rewrites old invitation
comments. A decided release keeps its own issue until its run finishes.

The signed-in Client's decision is posted as a comment on that same issue,
together with the complete saved checklist and release action. This keeps the
request and discussion comments intact and avoids repeatedly growing the issue body. Request changes closes the issue
immediately unless it starts a temporary-hotfix rollback. Accepted releases close
with their persisted outcome; missing, pending or reconciliation-required work
keeps them open. A temporary hotfix starts its own issue with the existing review
notice, and its Client decision uses that issue too. These issues project saved
Launchplane records. Editing an issue never accepts a release or changes a
promotion gate.

A candidate publication lock serializes issue creation, request-body updates,
reminders, decisions and outcomes across replicas. Invitation mutations
recheck saved candidate decisions under that lock. Checklist compilation and legacy carryover reads do not hold this
lock. The saved decision is acknowledged afterward under its own publication lock;
those transactions never nest on the acceptance path. A lost issue-create,
decision-comment or storage acknowledgement is recovered from the existing issue rather than creating another. New candidate
issues must be authored by the configured Delivery App. Candidate lookup stops at
the page containing its marker or an issue older than
the saved request, using creation order. A later decision can reuse the preceding
published decision's exact issue URL. Closed repository history alone cannot block
publication. Pending-candidate supersession and legacy request discovery scan the
open issue inventory, bounded to 1,000 issues and PRs; each comment lookup is also
bounded to 1,000 entries. Incomplete
reads, ambiguous candidate identities or missing source-control access refuse
publication; they do not authorize a release, change access or create credentials.
The Client must already be able to read the product repository for the mention
to notify them.

Legacy shared threads are read only for carryover. A pending request for the exact
candidate moves into its candidate issue with the original request and a link
back. An adopted receipt resolves back to that original comment and its creation time;
the receipt itself is never substituted for the request. The original comment
remains unchanged. Carryover includes the supported release-page link, adds no
second Client mention or acceptance requirement, and preserves the original reminder deadline
and an already-sent reminder. Only after the candidate issue exists does the
shared thread close with a pointer. A legacy request that has a published decision
can instead point to its existing decision issue. Closed historical threads
are preserved with their existing decision links. Pending requests remain open until carried over or decided.
No real product or destination is configured in source.

The manual receipt-adoption route remains for legacy manual or former-App requests.
It does not serve new candidate issues. The shared-thread replacement and
announcement-history machinery from the original receipt-hardening scope in
[#3085](https://github.com/cbusillo/launchplane/issues/3085) is no longer used by
new requests. Existing receipt-adoption and historical decision recovery still
need their own trust qualification; this change does not globally activate that
retained work.

For an already-sent manual request or a request from a former App, a signed-in
admin uses `POST /v1/release-review/requests` with the current
`product`, `checklist_digest`, `reason`, `adopt_issue_number`,
`adopt_comment_id` and `dry_run: true`. After reviewing that result, the same
request with `dry_run: false` posts only an App receipt to the selected issue.
The original comment must belong to that open issue and contain the current exact
candidate marker, with no replacement/completion or intervening Client decision.
The existing admin permission and browser CSRF checks apply. No Client decision,
mention, original edit or new invitation is created. Retries discover the same
adoption marker; the ordinary publisher can then carry the request into its candidate issue silently.
An App attestation on a manual destination supplies trust without trusting its
human author or borrowing another App's credential. Adoption refuses when another
App-attested destination already exists. The original manual comment is retained unchanged, including after release completion.
The invitation greets the Client, shows the Client test notes for changes they
reviewed or were asked to review on preview, and asks them to open the release
page, check the testing site, and press Accept or Request changes. It explains
what Accept does and displays the update time in Eastern time. Engineering-only
titles are omitted; the complete checklist remains on the release page.
Its first visible line names **Release review** and asks whether the site is
working with these changes so they can go live. This is the site's release
decision, separate from the one-change preview decision described in
[Client review](owner-acceptance.md).

On a deliberate publication before the Client decides, each new candidate opens
one issue mentioning the Client and listing its test notes. A batch of changes
gets one candidate issue. Client-facing evidence is an existing product
preview decision or a bound per-PR review request in Launchplane's persisted
preview feedback; titles, labels and the existence of a preview are not classifiers.
Valid engineering release-test notes under the
[shared notes contract](https://github.com/cbusillo/codex-skills/blob/main/skills/github/references/cli-reference.md#ready-handoffs)
also appear in an existing mixed request or a decided release request.
The Client sees the real test steps and the source change, without the engineering
directive. Those steps alone never open an automatic request; publication still needs its
saved release request.
Neither kind of change starts publication from the worker.
For a batch landing, the stored landing plan binds the batch PR and merge commit
to its constituent PRs; each constituent uses its own review evidence and its
section of the batch's Client test notes.
An observation-only [historical completion](merge-train-historical-completion.md)
can also supply those constituents. Its active, typed successor must bind the
batch PR and checklist head to the persisted candidate, with a stable observed
base and matching constituent result trees. The entries remain stale: reading
them for notification creates no merge admission, release decision or approval.
Missing, inconsistent or conflicting completion evidence for a recorded batch
raises `ReleaseInvitationProvenanceUnavailable` naming the repository and batch
PR before publication; it never silently treats that batch as engineering-only.
Restoring correctly bound persisted evidence permits receipt-aware publication
and legacy invitation adoption without a new ping for already announced changes.
The invitation names each Client-facing member from its generated notes heading
and includes that member's instructions, rather than naming the synthetic batch.
Fenced examples cannot introduce member sections; duplicate member sections
refuse publication. The release still needs its own Client Accept.
Missing Client constituent notes or repeated constituent sections also appear as
`review.invitation_notes_error` on the supported release-review read and in the
admin/read-only page. The diagnostic names the recorded batch and constituent
and tells the admin to fix the batch PR's notes. It is derived from durable
train membership and current source notes on every read, so correcting the notes
clears it across worker restarts without a second failure record. It changes no
checklist digest, completeness, acceptance or release gate. An inconsistent
batch provenance record still refuses invitation publication without making the
release checklist unavailable through this diagnostic read. Missing lane versions use the same per-product, exception-type diagnostic bound.
Version reads continue every pass, and a successful pass clears the diagnostic
backoff so a new failure is visible.

Invitation sweeps run on one separate thread per worker replica. A cold or slow
GitHub lookup cannot occupy the accepted-release thread or stop the next
scheduled accepted-release pass. An event-controlled regression holds invitation
lookup blocked while the next release pass runs within the configured worker
cadence. Shutdown joins both threads; this is scheduling isolation, not a
provider latency guarantee. All existing checklist, candidate and release gates
still apply.
New candidate issue markers bind the checklist and product. Launchplane owns
the generated request body and refreshes test-note annotations for that same
checklist. Human discussion belongs in comments, which the publishers preserve.
The request time and reminder deadline stay fixed. Decision markers identify each saved action in the candidate issue's comments
or a standalone decision's original body. Legacy request and adoption markers are compatibility evidence for the carryover
path, never acceptance authority. Both retirement paths use the same separate
lock for mutations, refresh the target body and preserve a confirmed legacy
pointer. Historical discovery reads only open threads and does not hold that lock or the
candidate lock. Closed history cannot keep retirement scanning forever. Complete absent or retired legacy sets are cached
for that product, repository and Client identity for the worker's lifetime;
pending or incomplete reads remain retryable. Reminders follow durable receipts
before broad supersession cleanup, so a cleanup failure never duplicates a sent reminder.

A saved, still-current release request gets at most one reminder per open review
after three days, as a comment on its candidate issue. Its durable receipt prevents
duplicate reminders after restarts or lost responses. A direct request retry confirms the existing invitation without
sending a due reminder. This maintains the decided request; it never starts a
new release request because time passed.

Legacy marker-only requests need the receipt-only admin adoption above before
App-only discovery is enabled. The following read-only command can identify the
exact markers for an existing candidate; it does not perform adoption. Read the
candidate from the supported release-review endpoint rather than inferring it
from a shortened commit or a newer testing build. Preserve the original manual
request and use the reviewed service operation to add its App attestation.

Save the endpoint's exact `checklist.candidate` object as a private JSON file
and use the supported read-only marker command:

```sh
uv run python -m control_plane.release_invitation --product example-site --candidate-file /path/to/candidate.json
```

It prints the issue and comment markers and makes no service or GitHub request.

The review leads with the product, the viewer's role, the
testing-site link, and **What to test**. Each pull request appears as its own
check headed by its title linked to the pull request, with Markdown-formatted
Client test notes. Raw HTML is omitted; note links use HTTP or HTTPS and images
show their alternative text without fetching external resources.
Changes with valid `Nothing for the Client to test: <reason>` notes collapse
into one expandable count. The reason must be nonempty, and a change carrying
the product's review label cannot use that declaration. Invalid or missing
notes stay visible and block Client acceptance, including shared-repository
changes. Real test notes also request the change's preview review without a
label; see [Client review](owner-acceptance.md). This presentation
is display only: the checklist, its digest, and blockers remain per pull request. A collapsed **Technical details**
section identifies the **Current production version** and **Proposed production
version** (currently in testing). Accepting records approval for that proposed
version to become production; requesting changes replaces earlier approval or
an admin override. A viewer who is not the Client first reads who the Client is
and that only the Client's Accept starts (or, while held, approves) the release;
an admin also reads that their decision is recorded as an override and does not
start it. During a live temporary hotfix, the first line instead explains that
the Client's Accept keeps the fix and Request changes rolls it back; an override
is unavailable then. The Director keeps the current testing checklist for a
further hotfix; only other viewers see the live fix's saved checklist. The Director's normal review names the separate temporary hotfix control as the exception for breakage on the live site. The latest decision and its written feedback appear above
the checklist. Admins get a separate **Admin Approval Override** section
and approval-justification field explaining that their decision supplies
approval under their own identity and replaces an earlier
request for changes. A saved decision whose release record has not been
published shows that pending state beside the decision. In the implemented
normal release path, only the Client's
acceptance can start a release, and only as described under
[Acceptance starts the release](#acceptance-starts-the-release); every other
decision is recorded without deploying.

`GET /v1/release-review?product=<product>` serves the same checklist to the Client
and to callers already permitted to read the product or promote it. Decisions
use `POST /v1/release-review/decisions` and the existing GitHub human session and
CSRF protection. The named Client signs in without any policy role; see
[Client review](owner-acceptance.md). An automation token cannot submit a Client
decision. Identity
comes from the session, never from the request body. The product record's
immutable Client GitHub ID decides who can accept or request changes; separate
Client policies and grants are not used.

The server resolves Odoo revisions from release tuples and artifact manifests;
image-based products use deployed inventory runtime identities. GitHub compare
and commit-associated pull-request reads are paginated. Independent commit
coverage reads run with bounded concurrency so promotion status does not wait
for each network request in sequence; checklist aggregation remains in commit
order. Divergent history,
incomplete responses, unavailable source control, and missing lane evidence
fail closed. Every successful production promotion writes production's
environment record from the deployment it made, so the next review starts from
the version actually running. When the checklist cannot be compiled, the
response carries one fixed `unavailable_reason` code, shown on the review page
with the trace ID and logged with it. The `ReleaseEvidenceReason` contract in
[release_review.py](../control_plane/contracts/release_review.py) defines those codes.
Provider error text is never returned or logged, because it can contain private
URLs. Missing test notes and commits without a merged pull request are
visible checklist blockers. The [Client notes contract](owner-acceptance.md)
owns valid engineering-only declarations and supported historical spellings.
New checklists validate reasons and the review-label override. An existing
recorded Client Accept for the same artifact pair and real notes keeps its
binding; derived validation annotations do not change that release's identity.
Without that Accept, invalid or missing notes must be corrected on the PR named
in the blocker (the batch PR for batch landings). Changing the actual notes or
release facts needs fresh acceptance.
Previous preview acceptance is an annotation, never release approval.
Changes to existing shared Odoo addon sources appear in separate Client checklist
sections, with each repository's exact production-to-testing SHA range, merged
pull requests and Client test notes. The same commit coverage and missing-note
checks apply to product and shared repositories. Added or removed sources,
unexplained selection changes, and ambiguous or inconsistent source evidence
remain blockers. A failed shared-repository read or a non-forward SHA range stays an explicit
coverage blocker, preserving the existing release-scoped admin review path.
Launchplane uses that repository's existing scoped Delivery App access and never
adds a grant. The complete shared evidence is saved in the release decision and
published in its release record. Ordinary Client acceptance cannot waive missing
coverage.

The server reports checklist completeness for the Client button, including
missing notes inside merge-train batches. Historical shared-input overrides
remain readable, but replacing the blanket blocker with detailed shared coverage
changes the checklist digest and requires a new decision.

The decision stores the complete checklist and its digest. The digest includes
the production and candidate artifact and commit, repository, Client identity,
testing URL, and checklist contents. A generic-web promotion recompiles the
checklist; changed release evidence requires a new decision. An Odoo release
takes its promotion inputs from the decision instead: the accepted artifact, its
manifest and commit, and the saved checklist. It does not read testing's current
build or GitHub again, so a later merge or a GitHub outage cannot stale or stop
it. Testing's passing deployment of the accepted artifact must still be on
record, and every step still rechecks authority, holds, the production baseline
and target, the release window, website-settings applicability, backup and
rollback. Decisions do not expire merely because time passes. A later request for changes replaces acceptance of the same
checklist. Backup and deployment evidence remain independently required.

Recording a decision posts that complete checklist, actor, decision and reason
as a comment on the candidate's existing release issue in the product repository. A standalone
decision, such as a temporary hotfix, creates its candidate issue if none exists. The Client
does not need to open GitHub. The existing managed source-control credential
must be able to read and create issues in that repository; this feature creates
no credentials or grants. Launchplane saves the decision before publishing its
record. A failed publication leaves the decision visible but cannot approve a
promotion. Recording the same pending decision retries its publication with the
same decision ID, including recovery when GitHub accepted a write whose response
was lost. Repeating the product's newest published decision records nothing new,
so a second Accept never replaces the acceptance a running release depends on. GitHub issue contents and membership never decide release contents or
approval; the saved Launchplane decision remains authoritative.
The published record describes the saved decision's `release_start`, rather than
recomputing its effect from current Client settings: promotion, promotion with
the rollback drill, hotfix rollback, or no production release. Acceptance with
no saved start records approval only; requests for changes withdraw approval,
and admin overrides do not start a release. These statements describe the
recorded action, not proof that its operations completed. Publication retries
preserve existing historical issue bodies, including older wording.
The saved URL commits with its acknowledgement transaction before publication
returns. Lock waits are bounded to five seconds (or an earlier configured statement
timeout); storage failures leave the saved decision pending for retry.
The PostgreSQL transaction lock and local file lock release when their worker exits;
an interrupted acknowledgement recovers the existing issue by its marker before
any new creation. Local SQLite publication requires a file-backed database so
separate processes share the file lock.
Each saved checklist is published once, in the issue body for a standalone decision
or in its decision comment on an existing candidate issue. If GitHub rejects publication, the
decision remains saved and promotion stays blocked; records are not split into
comments. Retry recovery finds the earlier issue by the marker on its first
line, `<!-- launchplane:release-decision:<record id> -->`, so a record written
before a wording change is still found. Multiple `Client test notes`
sections are collected together; CI checks presence, not their number or content.

GitHub attributes commits landed through a merge-train batch pull request to
that batch PR only, so the checklist shows the batch PR, not its constituents.
The batch PR body therefore carries every constituent's test notes under the older `Owner test notes`
heading, which every pinned version of the CI action accepts, each
under its own subheading, which satisfies the CI requirement below and shows
the Client each change's notes once; see
[Merge Train Policy](merge-train-policy.md#pr-native-landing). A constituent the
batch body names as having no notes is still a release blocker, as it would be
on its own.

Product CI must require a nonempty test notes section on every pull request,
including changes that need no manual test. Write **`Client test notes`** once the
repository pins the action at or after the commit that introduced that heading;
with an older pin, keep **`Owner test notes`**, which every version accepts. The shared
`.github/actions/owner-test-notes` action checks presence only, using the pull
request event as data without checking out or running its code. Run it inside an
existing required CI job and include `edited` among that workflow's pull request
events so editing notes reruns the gate. Pin the action to a full Launchplane
commit SHA. The product repo contract includes the integration pattern.

An admin with the existing `product_profile.write` capability can record an
`overridden` decision through their own human session, with a nonempty reason.
This records the admin's identity and never impersonates the Client. An
override can account for missing notes or missing Client setup, but cannot approve
an unavailable checklist or a different artifact. The override is scoped to the
same release digest as a Client decision and does not bypass backups.

Product records declare `production_use` as `live`, `prelaunch`, or `unknown`.
Only an explicitly authorized `prelaunch` product is exempt from the release gate.
The bounded Director-agent never-live classification persists
`production_use_authority=director_agent` and supplies no production exemption.
Existing explicit classifications retain their behavior; a current authorized
`product_profile.write` dry run and reviewed Apply can reconfirm one explicitly.
The plan and Client-settings panel show that this reconfirmation enables initial
production deployment without Client release review. A release-switch change
does not reconfirm it, and a full-profile write cannot reset its provenance.
Existing records default to `unknown`, which requires review. No real product
names or classifications are supplied by code or checked-in configuration.
The Director must review this distinction before deploying the gate; deployment
does not change product classifications, Client identities, or existing grants.
The Director changes classification in the Client panel through
`POST /v1/product-profiles/{product}/production-use` under `product_profile.write`: dry run,
Apply bound to the reviewed plan digest, audit record, and profile read-back.

The gate applies to generic-web promotion routes. Odoo evaluates it before
backup in the combined run and again before direct promotion.
Readiness and direct dry-runs remain available
while a Client decision is pending. Recording a decision never merges or
dispatches a workflow. The [overall direction](https://github.com/cbusillo/direction/blob/main/DIRECTION.md#stop-boundaries)
owns who may start a release; the normal acceptance-started implementation is
described below.

The Director can also ship a temporary hotfix for live breakage before the
Client accepts it; see [Temporary hotfix](#temporary-hotfix). An admin override
or an existing grant is not that path.

## Acceptance starts the release

Each product profile records `release_on_acceptance`: `held` (the default for
every product), `promote`, `promote_with_rollback_drill` (Odoo or generic web), or
`director_standing` (Odoo or generic web). An admin with
`product_profile.write` changes it in the product's Client settings, through
`POST /v1/product-profiles/{product}/production-use` with the optional
`release_on_acceptance` field: dry run, Apply bound to the reviewed plan digest,
audit record, and profile read-back. A held profile serializes exactly as it did
before the switch existed.

When the product's recorded Client accepts an eligible Odoo or generic-web
release that is not held, the decision stores `release_start`, fixed at that
moment. An accepted release never records a product live: a prelaunch Odoo
product stays `prelaunch`, with its crawler protection, after its first and
later releases. It becomes live only when an admin records that explicitly
through `POST /v1/product-profiles/{product}/production-use`, when its Client
starts real business on it, and its noindex is lifted through the explicit
[website indexing](odoo-website-settings.md#prelaunch-crawler-protection) route.
Under `director_standing`, a recorded Director release request
(`POST /v1/release-review/requests`) for the exact versions starts the ordinary
gated release from standing acceptance instead. Generic-web
prelaunch behavior is unchanged. Recording it starts nothing by itself. Launchplane's Odoo stable worker
checks about every 30 seconds and queues the same operations the admin's
Release panel queues:

1. a verified production backup;
2. the promotion with that backup, which deploys, runs post-deploy and health
   checks, and rolls back on failure. Odoo queues its existing Release operation.
   An in-place Odoo release uses that verified snapshot and PBS capture as its
   backup and takes no in-guest logical backup; two-slot and first releases
   still take theirs. Generic web runs its existing promotion through
   the durable provider-operation runner, with a target fence and heartbeat;
   its promotion record names the deployment and automatic rollback outcome.

A checklist accepted before this rule with a bound `first_live_origin` still
completes as it promised: all backup, promotion and rollback-drill steps must
pass before the indexing-only continuation removes its managed noindex element
and records `production_use: live`. New checklists bind no `first_live_origin`.
Failed and rolled-back releases retain prelaunch protection. The release waits for configuration completion;
an inverse is stopped. See [native indexing](odoo-website-settings.md#prelaunch-crawler-protection).
Enabling a real release mode or accepting a first-live candidate remains a
separately authorized production action.

For Odoo or generic web, a signed-in admin can record `director_standing` through the
same reviewed Client setting. This explicitly records that the named Client is
the Director and that the Director's standing acceptance starts releases.
Admin permission never implies that a Client is the Director. The attestation
also covers that Client's change acceptance on their other products, described
in [Client review](owner-acceptance.md); it starts no release there. A machine caller
can prepare a dry run but cannot apply this mode. Changing the recorded Client's
immutable identity resets this mode to `held`.

The worker compiles each complete candidate's checklist and records an accepted
decision under the recorded Client's identity, with
`acceptance_source: director_standing`; it does not claim a human clicked Accept.
It publishes that exact checklist through the existing release-record path
before queueing the backup. Publication retries reuse the saved decision.
Creation is insert-if-absent: replicas racing on the same decision ID publish
the stored winner, retaining its original Client identity and decision time.
Publication updates only an existing decision's empty issue URL under a storage
lock; a stale writer cannot clear or replace an authoritative publication or
rewrite the checklist and audit fields.
The Client's decision route uses the same creation and publication operations,
so a Client retry cannot upsert a stale unpublished snapshot over the worker's
publication. An already published winner needs no further source-control lookup.
Missing notes, missing lane identities or a Client, a held product, a prelaunch
product without that request, and a request for changes or admin override on that checklist start nothing.
After a stopped release, a ready candidate receives a fresh standing acceptance,
including when its checklist is unchanged, once its normal testing deployment
has qualified it again after the failure. Run the supported testing deployment
for the same artifact after fixing the failed prerequisite; no new Accept click
is needed. A persistent failure waits for another passing testing deployment
instead of creating releases on each worker tick. An explicit step cancellation
does not automatically start a replacement release of that checklist.
The fresh decision publishes its own
release record and starts with a new verified backup; it never replays or changes
the failed release's operations. Outstanding provider effects and rollback
reconciliation still block a new release. No agent receives a promotion grant
and no product workflow calls Launchplane. Enabling this setting is a production-release activation; prepare
and verify the Client, testing lane and backup policy before applying it.
Incomplete standing reviews back off for five minutes on each worker; changing
the profile or lane versions triggers a fresh review. This timer never supplies
acceptance or replaces the checks immediately before a release effect.
A product using explicit Client acceptance still needs its Client to Accept
again after a stopped release; a repeated Accept while a release is running
still returns the original decision.

The stable worker advances Client releases on one background thread per replica,
so a generic-web deploy or rollback wait does not block queued Odoo operations.
Shutdown finishes an admitted operation and starts no further product release.

## Temporary hotfix

The [overall direction](https://github.com/cbusillo/direction/blob/main/DIRECTION.md#stop-boundaries)
lets the Director ship a temporary hotfix for live breakage before the Client
accepts it. On the review page, the Director, and nobody else, sees a
**Temporary hotfix** section. The Director is the signed-in person whom the active
authorization policy names as administrator by immutable GitHub ID. The section
puts exactly the listed candidate live and asks why. The browser records it
through `POST /v1/release-review/decisions` with `decision: temporary_hotfix`, the
current `checklist_digest` and a required `reason`, under the session's CSRF
protection.

The route refuses with `403 temporary_hotfix_denied`:

- agent and workflow tokens
- other admins, including holders of `product_profile.write`
- the product's own Client

It refuses with `409`:

- `temporary_hotfix_unavailable` for a prelaunch, `director_standing` or
  non-Odoo/non-generic-web product, or one without a prod lane or Client
- `temporary_hotfix_unavailable` while a release step is running
- `temporary_hotfix_unavailable` when testing carries what production runs
- `temporary_hotfix_unavailable` when no Client-accepted release has a passing
  production deployment to roll back to; the admin override and hand promotion
  remain available then
- `release_checklist_changed` for a stale or unavailable checklist
- `release_checklist_incomplete` for an incomplete one

The decision binds the exact checklist digest, so it puts live exactly the
changes listed. Keeping it to one small change is the Director's judgment.

The hotfix runs on the gated path described above, whatever
`release_on_acceptance` says; that setting only decides what a Client's Accept
does. The worker records a verified backup, then the promotion, with its release
record, post-deploy and health checks, and automatic rollback or Odoo recovery.
Each step carries a `temporary_hotfix` grant that names the decision and the
Director. Before each step and each provider effect, the worker checks again that:

- the decision is still the product's newest one
- the active policy still names the Director as administrator
- the lanes still carry the checklist's versions

Removing the Director from the policy, or recording a newer decision, therefore
stops the hotfix before its next effect.

The hotfix's release record is created in the product repository before
anything deploys. It is the Client's notice:

- it mentions the Client
- it says plainly that an urgent temporary fix is going live before their review
- it gives the reason and links the review page (built from
  `LAUNCHPLANE_PUBLIC_URL`)

While the hotfix is going live, Client decisions return
`409 temporary_hotfix_in_progress`. Once it is live, the Client's review page
shows that exact checklist (`reviewing_temporary_hotfix: true`) with the reason:

- **Accept** records a normal accepted release with no `release_start`; the
  fix is already live.
- **Request changes** records the decision with `release_start: rollback`.
  The worker then rolls production back to the newest Client-accepted release
  with a passing production deployment, under the Client's release grant. It
  uses the existing paths: an Odoo rollback operation, or generic web's fenced
  rollback. This rollback runs even while releases are held.

The review links the live site, because testing may already carry newer work.
Until production no longer runs the rejected candidate, every new decision
returns `409 temporary_hotfix_rollback_in_progress`, including the admin
override and another hotfix. If the rollback stops (it fails, or its provider
outcome needs reconciliation), the existing admin rollback or reconciliation
path takes production off the rejected fix, and decisions resume. If a Client
decision's release record could not be published, the review stays open on the
same hotfix, even when the Client edits their reason, and a rejection keeps its
rollback.

The admin override is refused while a live hotfix awaits the Client. The
Director keeps seeing the current testing candidate, so a further hotfix binds
the right version. A later hotfix replaces the pending review, and a rejection
still returns to the last Client-accepted release. There is no deadline,
extension or per-product limit. The next normal release includes or replaces
the fix as usual. A failed hotfix stops like any release; the Client's review
then shows the ordinary checklist.

The isolated rehearsal, `tests.test_temporary_hotfix`, runs on the
`example-site` test product with SQLite and synthetic providers. It covers
start, Client acceptance, Client rejection with rollback, the refusals, and
the policy recheck.

### A control-plane replacement drains release effects first

The shared self-deploy route records a database admission fence before changing
the provider. Its transaction lock also covers backup and Odoo release claims
(including failure recovery), standalone Odoo testing target replacement claims,
and generic-web release reservations. Product-event testing and preview reservations
share this same fence, including fresh admission, expired-lease retry and
supersession. Their scope comes from the product reconciler's contract, rather
than a second operation queue. A Client can
accept while replacement is preparing; that decision and pending steps remain
durable, but no new release effect starts behind the fence. Operations admitted
before it finish their admitted backup, deployment, drill, post-checks or
compensation and commit normally. Separately queued Odoo compensation remains
durable and resumes on replacement workers if it was not yet admitted. The API
remains available during this drain. Admitted standalone testing replacements
also block dispatch until their terminal worker write commits; pending replacements
wait for matching replacement startup, and old workers stay fenced. Testing
replacements retain their existing lane ownership, authorization and uncertain-effect
reconciliation rules. Production release and backup gates are unchanged. Completed step IDs
are reused after replacement, so polling or a worker restart cannot duplicate
their effects. The release read explains the pause; the engineering runtime read
exposes `runtime.release_drain`, its running operation IDs, and up to 100
operation details with kind, state, product, `lease_owner` and expiry. Total and
truncation fields distinguish a complete diagnostic list from a partial one;
provider coordinates, request bodies and idempotency keys are not exposed.

`POST /v1/drivers/launchplane/self-deploy` uses its existing authorization and a
fresh, never-reused `deploy.oauth_env.LAUNCHPLANE_DEPLOYMENT_MARKER`. The workflow
generates it from the run and attempt; direct callers supply a new marker for
each new intent. While operations run it
returns `result.deploy_state=draining`, without changing provider configuration
or caching that poll as a completed idempotent response. Repeat the same payload
and key until it returns `requested`. The Deploy Launchplane workflow does this
with its existing request action. Each drain poll renews a two-minute pre-effect
fence; an abandoned drain expires without stranding pending Client releases.
The bounded deadline, timeout alert and supported fresh-request continuation are
documented in [operations](operations.md#self-deploy-drain-timeout-and-continuation).
Final admission rechecks the fence and running operations under the same lock.
The typed Odoo and shared backup queues also contain workflow-started operations;
their claims pause at this worker boundary and resume after replacement. Worker
debug logs report that pause, and the runtime read exposes its cause. Agent-started
rehearsals also participate through their route, independently of caller scope.
Other families keep their existing request and worker-claim boundaries.
An active provider request returns pollable `dispatch_in_progress`, also without
caching the intermediate response. Running reservations remain blockers even
after lease expiry: losing a heartbeat does not prove a provider call ended.
An expired `reconcile_required` event-testing deploy is diagnostic only when
the existing target execution lock confirms that no old worker owns its effects.
Its lane reservation and unknown outcome remain held; replacement does not
authorize replay, retry or retirement. Occupied locks, active leases and effect
families without that exclusion proof still block, ending in the bounded
diagnostic refusal if they cannot settle. Terminal records do not block.
The durable provider runner records an exit receipt after its adapter, heartbeat
and final settlement attempt have ended. A matching receipt makes a
`reconcile_required` reservation diagnostic, even while its former lease is
unexpired. The receipt binds the request fingerprint, attempt and `lease_owner`;
a retry cannot inherit it. The unknown product outcome and exclusive target
reservation remain unchanged. This proof survives service restart without
replaying or settling the product operation. Historical holds and interrupted
executors without a receipt keep the existing drain behavior.
Receipt persistence failure logs a bounded diagnostic and preserves the runner's
original result or exception; missing proof remains a blocker. Completed or
released reservations do not take the drain lock for a receipt.
Exact-request replay, expiry reconciliation, provider
observation, admitted heartbeats and terminal writes remain usable during the
drain; fresh/retried effects are refused. Matching image/marker startup admits
only the new worker generation. Reconcile an uncertain product operation through
its existing recovery route before retrying that product.
The request action tolerates network errors while polling the drain. Its
latest drain response is retained on timeout; a later failed request clears that
response to retain uncertainty. Rollback skips only positively pre-effect
outcomes. The authorized runtime read reconfirms its own matching image/marker
when repair refusal restored a request whose startup raced the repair.
The workflow performs this authorized read even after deployment or repair failure.
Keyed and keyless self-deploys use the same canonical request fingerprint;
per-caller idempotency response ownership is unchanged. A definite,
non-retryable 4xx refusal of the first environment write records `refused`, frees
this attempt's fence, and never dispatches or replays that request. The previous
fence is restored: a refused repair cannot unlock an earlier uncertain replacement
or unquarantine old workers. Timeouts, 5xx,
remote command failures, or failures after that write remain uncertain and fenced.
Bootstrap key-ring rollback keeps its existing expected-value/absence guards;
when those refuse uncertain compensation, use the explicit service repair input
with `bootstrap_secret_operation=preserve` after reviewing provider state.

Provider dispatch is recorded before its first effect and never automatically
replayed after an uncertain response. Per-request receipts survive later service
replacements, so an old lost-response request stays settled. Only startup of the exact requested image
and deployment marker confirms the replacement. The requested fence does not
expire, and old worker processes remain fenced even after confirmation. Pending
operations then run on the matching replacement workers. A changed candidate,
revocation or admin release hold still refuses forward release work. A lost self-deploy dispatch response returns
`self_deploy_reconciliation_required` on replay; matching replacement startup
can settle it without another dispatch. If no matching replacement starts,
the existing authorized self-deploy route accepts a new repair request with a
new key, a compatible immutable image, a fresh marker, and
`deploy.supersedes_deployment_marker` equal to the stuck fence's marker from
`runtime.release_drain`. The target must also match that fence. This deliberately
requests one new service replacement; it never replays the original dispatch
or clears the fence before matching API process startup. Confirmation precedes
the container health checks; failed deployment health starts a new repair fence,
and already admitted effects must still finish before that replacement.
Automatic service rollback
uses the same marker-bound repair, including same-image configuration failures.
After acquiring its fence, a repair polls that same request's draining fence
until admitted operations finish; the original superseded marker remains bound
to the repair intent rather than being compared with the repair's new marker.
For a cancelled run, manually dispatch Deploy Launchplane with the compatible
`image_reference`, a new `self_deploy_idempotency_key` and the exact
`supersedes_deployment_marker` from `runtime.release_drain`; this uses the existing
workflow authorization. Automatic runs cannot set the repair input. After gated break-glass restores a compatible
service, use this route to reconcile any remaining fence; never edit its DB row.
The `self_deploy_fence_conflict` refusal supplies the current fence target and
exact `supersedes_deployment_marker` in `records`, together with the requested
candidate `image_reference` and a new `self_deploy_idempotency_key` for a manual
Deploy Launchplane dispatch on the default branch. Start a new dispatch with
a fresh key for each repair attempt, and review other configuration inputs
deliberately. Review provider state and candidate compatibility first;
the workflow target must match the returned target. The failed workflow also
puts this response in its job summary. The workflow generates the fresh repair
marker. These inputs describe a new replacement request; the refusal does not
settle the fence or authorize an automatic repair. Repair inputs are returned
only for a fence awaiting replacement startup; a stale repair marker against a
settled or draining fence instead directs the caller to current runtime progress.
Provider-call serialization refuses a repair while an earlier service request
is still executing, so a late original dispatch cannot overtake that repair.
A drain timeout before dispatch requests no service rollback; its pre-effect
fence expires. Uncertain release outcomes retain their
existing stopped or reconciliation state and are never retried by replacement.
The reconciliation routes described below remain their supported recovery path.

The workflow prepares separate drain and deployment-observation budgets before
any provider effect. After `release_drain_complete=true`, image, marker and health
waits share a new deadline using deployment/health budgets and other Compose worker
graces. The release workers' drain allowance is excluded because their admitted
operations already committed. A broken replacement therefore consumes the
deployment budget rather than a two-hour capture window. Failed-image recovery
retains the existing service rollback and gated break-glass paths in
[operations](operations.md#launchplane-service-deploy-posture).

First rollout must still occur with no active or invited Client release:
containers running earlier code do not enforce this fence. The additive schema
migration also requires a schema-compatible repair image; an older image whose
schema guard rejects the new head cannot resume workers. The installed service
and both worker families were qualified (#3145), so Launchplane lands normally
during Client releases (Q160); a release holds only its own product's merge
train, as [merge-train policy](merge-train-policy.md#candidate-construction)
describes. This protects planned service replacements, not
arbitrary host loss or a forced kill of an unsafe provider effect; those remain
truthfully interrupted and require the existing reconciliation path. The isolated
rehearsal is `tests.test_client_release_redeploy`; it drains during each step for
both drivers, starts a separate replacement API process through its factory-store
lifespan and health read, reopens worker storage, resumes the drill once, and preserves failed
forward outcomes after automatic recovery. PostgreSQL integration separately
proves both admission-versus-drain race orders with real database locks.
`tests.test_testing_replacement_redeploy` additionally signals a separate Odoo worker
process during an admitted synthetic testing replacement and checks its terminal
commit before self-deploy dispatch becomes available.
The local rehearsal uses synthetic providers and SQLite; its API starts in a
new process while the test reopens worker storage.

The runtime image uses the environment installed during its locked build;
startup does not resolve or rebuild Python dependencies. This lets a compatible
repair image start without package-registry access. CI qualifies the packaged
API and both release-worker entrypoints on an isolated network with PostgreSQL,
then recreates them against the same database and checks the replacement marker.
It also starts an isolated ordinary-agent worker replica to check its sanitized
startup probe uses the installed Python environment.
For the local `qualityGate.build.serviceCompose` command, first set
`LAUNCHPLANE_CI_POSTGRES_IMAGE` from the top-level environment in the CI workflow;
that workflow owns the PostgreSQL test image pin.

### Interrupted provider operations

Failures before any provider effect are recorded as terminal failures for this
release rather than silently retried. An expired promotion lease is shown as
`reconciliation_required`; the provider fence stays in place. The deploy recovery
route does not recover promotion reservations. For a Client-started generic-web
release, an existing scoped admin can select the exact decision through
`GET /v1/admin/generic-web/promotion-recovery/{product}/{decision_record_id}`.
The response contains an opaque recovery reference, reservation state and
checkpoint; it exposes neither the original key nor provider coordinates.
Selection does not call the provider or run health checks; `hold_unknown` means
the outcome still needs dry-run inspection.
`POST` to that path's `/dry-run` with a written `reason` inspects the original
accepted checklist, backup, reservation, target and durable promotion outcome.
Both reads require the existing product-scoped `product_environment.read`
capability and write no records or provider state.

The product's production **Actions** tab offers **Recover promotion** to a
signed-in administrator for generic-web products. Enter the original release
decision, promotion attempt, step and reason, then select **Review recovery**.
The card reads the stored original before the dry-run and shows its opaque
operation reference, state, checkpoint, proposed action and reviewed digest.
Input changes invalidate the review. Confirm the exact review, then select
**Apply reviewed recovery** once. The existing route checks current authority
and compares the reviewed digest again; any refusal or uncertain response stops
Apply. The browser records the attempt before dispatch, retaining the original
review for separate **Read back original operation**, including after reload.
An unavailable browser session store blocks dispatch. **Choose another
operation** permits other recoveries while the original remains unavailable
for another Apply in that browser session. Returning to that decision, step
and attempt restores its readback. No automatic retry or readback is sent.
Completed readback establishes reservation settlement, not release success.
Session and CSRF values are used only by the existing request transport and
never rendered or saved with the review. This card does not operate the
separate production-recipient recovery route or its writer-fence procedure.

Separately reviewed `/apply` requires the same reason, `recovery_reference`,
`expected_recovery_digest`, and current production-scoped
`generic_web_prod_promotion.execute` authority. Browser writes use the existing
session/CSRF protection; terminal-agent and workflow identities cannot apply.
Local admin tokens use the same scoped authority.
Recovery rechecks exact configured/running immutable images, operation deployment
IDs and current-lane runtime-identity health. It can finish interrupted health
checks on an exact, durably recorded successful deployment, or adopt a proven
final promotion or verified automatic rollback, preserving a failed release as
failed. It completes the exact reservation, finishes promotion/deployment health
evidence and repairs a lagging inventory in one compare-and-adopt transaction;
changed stored evidence refuses the transition. Completed recovery replays without
effects. No provider deployment, rollback, new reservation or grant is created.
Original promotion workers also fence their evidence writes in the same database
transaction as the lease check, so a paused worker cannot overwrite the recovered
records after its lease expires. Before deploying, the pending promotion stores
the previous production deployment and inventory lineage; a rollback checkpoint
can then identify its exact recorded rollback deployment after a process crash.

Active leases wait. Missing, ambiguous, changed or unknown evidence, no-effect
reservations, unfinished deployments, failed health checks, and unproven or failed
rollback deployments remain held. A deployed image alone never proves the
promotion or its checks succeeded. This is admin-assisted reconciliation, not
unattended crash recovery or an automatic retry. Real recovery still requires
the Director's separate authorization under [DIRECTION.md](../DIRECTION.md).
Recovery also holds when the current lane has no verifiable health URL. Recorded
failed health checks are retained as failures. Older interrupted rollback records
without the saved target evidence remain held. Successful recovery settles the
existing accepted release step; the release worker can continue any remaining
steps under that decision's normal acceptance and hold checks.
The Dokploy observer supports Compose and Docker-backed application targets.
Application recovery requires the original saved provider reference, actual
service image, independently inspected immutable running images and this
operation's deployment identity, with converged processes and a settled rollout.
Missing, ambiguous or changed evidence stays fenced; apply observes again and
requires the reviewed proof to remain current. Automatic rollback uses the
effective durable deployment's provider reference, while a drill uses its
captured plan. Compose behavior remains unchanged. Runtime identity proof
supplies neither volume recovery nor permission to retry an uncertain deployment
or perform a live recovery operation.

With `promote_with_rollback_drill` it then runs the rollback drill:

3. a rollback to the production version the Client's checklist was compiled
   against, at that artifact's newest passing prod deployment. It never uses the
   default "previous deployment" choice, so an image recorded as a failed
   promotion cannot be picked;
4. a second verified backup, because backup evidence is single-use;
5. the same promotion again.

The rollback restores the checklist's production version, so the checklist
recompiles to the digest the Client accepted, and that acceptance covers the
second promotion and nothing else. A product drills once per version of the
rollback code. After a release's drill passes, both `promote_with_rollback_drill`
and `director_standing` behave as `promote`. A drill counts only when its
acceptance was recorded at or after `ROLLBACK_DRILL_CODE_CHANGED_AT` in
`control_plane/client_release.py`; a change to the rollback or promotion path
moves that marker forward in the same pull request, so each product's next
accepted release drills again on the new code. Standing acceptance records the
same drill sequence until a drill has passed for that product; the first
promotion alone or a failed drill does not qualify it. Each decision retains the
release sequence stamped when it was accepted.

Odoo and generic-web products use this same sequence and acceptance checks.
Generic web redeploys the explicitly selected passing production deployment's
recorded image, verifies its runtime identity and health, and restores that
version's inventory before the second backup and promotion. Its drill uses the
same provider fence and durable step reservation as promotion; an unknown
rollback outcome stops the run for reconciliation. A failed drill or second
backup never starts re-promotion. Automatic rollback after a failed promotion
remains permitted even when the Client's forward release authority is revoked.

Generic-web testing qualification admits each fresh forward production attempt.
After that attempt starts, a newer or failed testing deployment does not interrupt
its accepted production work. The generic drill's rollback checks Client release
authority until its own first marked effect. The recipient inverse checks until
its own replacement-writer pause dispatch; earlier peer parking still requires
authority. After the relevant boundary, they finish the bound restore or protective
cleanup under the original lease and target/publication fences, even if a newer
decision or hold stops fresh work.
They do not depend on testing. Separate recovery Apply still requires the current
accepted release and the original operation key. The second backup and promotion
still require the accepted artifact and source to qualify in testing again. A
same-artifact qualified retest uses the existing acceptance and checklist digest
for an unstarted source-held promotion with still-current backup evidence.
Failed backup operations and expired or consumed captures retain their existing
fail-closed outcomes; a retest does not recapture or restart them.

A typed source refusal before any promotion provider effect leaves that accepted
promotion step unstarted.
The service can retry it after testing qualifies, including after repeated
refusals. Repeated refusals do not turn an unstarted step into an interrupted
deployment. An existing or dispatched attempt keeps its original recovery fence;
a qualified retest cannot stand in for proof that its uncertain effects ended.

Odoo stable replacement admits both the recorded lane build and the provider's
runtime identity before writing a pending deployment. A temporary source-history
outage before replacement writes keeps the accepted operation pending without a
failed production deployment record or a delivery-failure incident from that
attempt. Testing refusals still record failures; dispatched or uncertain attempts
keep their failure evidence and recovery fences. Backup gates are unchanged.

Before the first backup, a generic-web drill requires a deployable passing
production record for the checklist's exact artifact and source commit. A
missing target is shown as a release blocker without changing production.
For an interrupted drill, use the same scoped admin recovery route above with
`?step=rollback` on selection, dry-run and Apply. It binds the original target
through the original deployment and reservation fingerprint, verifies the exact
recorded rollback deployment against the provider's configured/running image,
deployment ID and current health, then adopts the existing result atomically.
It starts no provider effect and grants no access. Active leases, no-effect
reservations, missing or changed records, failed health and unproven runtime
stay held; a completed adoption replays. Normal acceptance and hold checks
still gate the second backup and re-promotion.

A queued generic-web backup keeps its existing saved-pair authority. A new testing
operation or current-recipient rebind alone does not terminally fail that admitted
capture. Its worker still rechecks the current decision, Client, release hold,
production boundary and complete saved testing pair at every stage; failed or
changed saved qualification still refuses. Fresh backup queueing and promotion
admission use the stronger current-recipient and unresolved-operation checks.
An unresolved testing operation reports `candidate_operation_unresolved`, while
fresh release work waits for it to finish. A waiting accepted release retains its
merge-train hold while its saved pair and continuation checks still qualify.
Permanent decision, lane, inverse and drill blockers retain their previous effects
on that hold; the public release view still explains fresh admission waits.

Each step runs under a `client_release_acceptance` grant that names the
decision. Before a fresh backup or promotion is queued, the worker checks all of the following:

- the decision is still the product's newest one, `accepted`, published, and by
  the product's recorded Client;
- releases are not held, and the product is not `prelaunch`;
- the production and testing lanes still carry the checklist's artifacts;
- the recompiled checklist digest still equals the decision's, and it is
  approved.

The worker repeats the decision, Client and hold checks before forward provider
effects. The promotion still checks release approval for the exact candidate and
the verified backup. Once generic-web production has changed, automatic rollback
remains allowed to restore the admitted previous deployment even if acceptance
is withdrawn. A crash or uncertain provider outcome keeps the provider operation
fenced for reconciliation rather than repeating the release.

A changed testing candidate stops the next fresh backup or promotion, and never
falls back to a newer testing build. A newer decision or a hold stops fresh planned
release work. Once a generic rollback starts, or a recipient inverse dispatches its
own replacement-writer pause, its protective restore finishes under its original
fences. A failed or
cancelled step stops forward progress; the successful rollback drill never runs
for a failed promotion. An admin override never starts a release; it stays a hand
promotion from the Release panel. No automated identity gains a promote right,
and an automation token still cannot submit a decision.

Accepted-release advancement has its own serial worker loop. An unrelated Odoo
reconciliation, provider wait or preview sweep cannot delay its next pass. A pass
that is still running finishes before another begins, and shutdown joins admitted
promotion or rollback work. Queued Odoo operations still use their normal worker;
generic-web steps executed by the release pass can continue independently.

The worker also reconciles an already accepted generic-web promotion or rollback
under that step's original key. It checks the current decision, Client and release
hold before each scan. Native recipient observers may adopt a proved terminal
outcome or retry only a positively absent, retry-safe original attempt through
the durable runner. Standard promotion and drill recovery share the admin
surface's exact provider inspection and atomic adoption. Unknown outcomes and
active leases remain held. Reconciliation scans are rate-limited per product;
they never mint a replacement step or grant a caller promotion access.

During self-deploy drain, original observation and completion adoption remain
available. Fresh or reacquired provider effects still require drain admission
and the existing acceptance, source, backup, lease and writer checks. A permanently
fenced writer attempt is adopted as failed with no writer effect; it is never
replayed or reported as a successful release. Failed and cancelled steps still
stop forward progress. Existing reviewed admin recovery remains supported.

For Odoo, promotion admission pins the checklist's production artifact and its
passing deployment in the operation's initial checkpoint. The worker verifies
that binding again before the first production write and records that write's
boundary durably. A determinate deployment or post-deploy/health failure commits
the failed promotion and queues its recovery rollback in one lane-locked
transaction. Recovery explicitly names that failed promotion and redeploys only
the pinned artifact with existing data; it does not restore a database or reuse
a backup for another forward promotion. It verifies post-deploy, health,
canonical URL, logos and runtime identity through the existing replacement path,
and writes the recovered deployment, inventory, release tuple and rollback
outcome. The release stays failed, with a separate `recovery` step in its
readback, labeled automatic recovery rather than a rollback drill. Failure on
the second promotion has its own recovery operation. A missing passing baseline
prevents the first backup from being queued and appears as `blocked_reason` in
the release run.

Recovery uses the original admitted acceptance, even if releases become held,
the Client changes, a newer decision replaces acceptance or testing moves after
the first write. Its worker checks the exact source operation, original
published decision, failed promotion and pinned passing deployment; it supplies
no caller promotion or manual rollback permission. Missing recovery provenance
holds the lane for reconciliation. Pre-write failures queue no recovery. A lost
response, unobserved deployment, post-deploy timeout, interrupted recovery or
expired lease after effects remains `reconciliation_required`; the worker does
not replay an uncertain write or report it passed. A determinate failed recovery
is recorded as failed and is not automatically retried. Admin reconciliation is
still required for uncertainty; deployed-path qualification is separate from
these deterministic provider tests.

Queued Odoo administrator promotions and rollbacks also hold uncertain effects
for reconciliation. Synchronous non-worker callers retain their existing result
handling. Client promotions queued by an older worker without a recovery pin
are refused before writing; requalify pending release operations when deploying
this worker, and record fresh acceptance if such a release was stopped.

The review page says before the Accept button whether accepting puts the
version on the live site, naming it, or whether releases are held. After
acceptance it shows each step's status. Progress belongs to the reviewed release:
a new testing candidate does not show an earlier release's completed steps.
The just-completed release remains visible while testing and production both
carry its candidate, and an active temporary hotfix retains its own progress.
A stopped step also shows its bounded,
redacted recorded reason and code. Expand **Failure details** for the failure
record, operation and recorded trace IDs. Cancellation can replace an operation's
saved trace with the cancellation request's trace. A missing saved trace says **Not
recorded**: this includes older queued operations and generic-web reservations
stopped before a response was saved. New queued backup and Odoo release
operations persist a trace; generic-web reservations expose their saved response
trace after settling.
The activity read derives stopped-step events from those same operations, with
the reason in `summary` and record, operation, decision and available trace IDs
in `records`. Reading this evidence never retries a stopped release.
An admin can continue the original accepted generic-web release after a proved
pre-capture failure or an unused capture expires or is superseded, using
`POST /v1/products/{product}/releases/{decision_record_id}/backup-continuation`.
Send a concrete `reason` first; this review changes no operation or provider.
Send the same reason with `apply: true` and its `expected_digest` to requeue the
same stopped or preceding backup operation, including the second backup in a
rollback drill. The Director's authenticated agent or an existing
admin applies through `client_release_backup.continue`, a write control covered
by the Director agent's existing standing authority. Review uses
`product_environment.read` and reports `apply_authorized` for the current caller.
No direct capture or promotion permission is supplied and no acceptance is
recorded. The normal worker performs fresh capture, verification,
promotion, checks and the decision's rollback drill.

Terminal `backup_preflight_unavailable` with the exact retained `backup_preflight`
stage, or `backup_source_busy` with empty progress, qualifies only with no result
and no cancellation. Other empty progress and partial captures remain unknown.
A completed passing capture qualifies only when its exact verified evidence is
expired or superseded and remains unused. Future or invalid timestamps, changed
backup authority, a newer decision, held releases, changed source pair, missing
rollback baseline or a later started step refuse. Native rollback-drill history
may precede backup two, but current-attempt effects or reservations refuse.
An exact native attempt that refused before dispatch may retain preparation
metadata and a pending promotion. It qualifies only with the original key's
reservation absent, unchanged no-dispatch custody and no scoped writer, fence
or rollback witness. Any saved attempt metadata must match that original key;
a refusal before its snapshot needs no invented metadata. Only that attempt's bound pending promotion is
excluded from consumption; another consumer still refuses. This applies to
both the first promotion and the final promotion after the drill inverse.
Apply compares the exact reviewed operation, backup, recipient custody and
pending promotion under the same
source lock used by capture and promotion, then atomically publishes a pending
operation and pending gate with no passing evidence. The operation retains its
complete prior attempt and backup record, review digest, authenticated actor,
reason and time. Repeating an applied review returns its receipt, even after all
release steps complete, without requeueing. Consumed captures and stopped
promotions still require their own supported recovery. Inspecting release progress alone never retries
anything. Known expired or superseded evidence leaves an unstarted release
waiting for this continuation; a source-busy promotion before any effect also
waits. Progress offers continuation only while the shared capture-eligibility
checks pass; a fenced capture instead requires reconciliation. The generic-web
HTTP adapter reports these pre-dispatch refusals as `409 generic_web.admission_refused`
with its fixed, redacted description. Continuation refusals return a bounded cause such as
`backup_capture_outcome_not_proven_absent`, `release_acceptance_no_longer_current`
or `backup_continuation_review_changed`; unexpected evidence errors retain the
generic `backup_continuation_held` response. Planning inspects credential metadata
without decrypting capture values.

For an Odoo accepted release, this same route can review and continue an original
promotion that failed before replacement dispatch. Review is inert; Apply queues
the original promotion for the normal release worker and can therefore resume
production delivery. Source activation, progress reads and worker ticks never
reopen a failed operation. The request, response, authenticated caller checks
and `client_release_backup.continue` action are unchanged.

The original promotion operation must retain its exact decision-derived key,
request, fingerprint, Client authority, candidate, passing backup gate (its
verified capture, or the logical backup an earlier attempt took) and failed
promotion record. Its promotion must carry the backup guard's affirmative
`infrastructure_provider_effects_status=not_started` receipt and held source
lock, with no deployment or post-deploy effects. Its durable operation must
also lack a first-production-write checkpoint. Missing receipts or records from
another family do not establish safety. Unknown, partial, running, cancelled or
already delivered outcomes cannot be deployed again through this continuation.
An original that stopped after `promotion_started` without producing a result,
for example when its checklist reread failed, also qualifies when it has no
error code and no first-production-write checkpoint, and no promotion record has
used its infrastructure backup. It is archived in `previous_attempt` with no
`previous_promotion`.

Review rechecks the current accepted checklist and Client, unchanged production
and testing versions, release holds and window, recovery deployment, verified
unused infrastructure backup and its freshness, and a ready current replacement
plan. The current provider target and runtime must match the original pinned
passing production deployment. Missing original physical target evidence
refuses continuation. Changed plans, targets, backup evidence or decisions
invalidate the review digest. Apply repeats qualification under the existing
lane, product-authority and backup-source locks, rejects competing work and
draining, and compares the original operation before committing.
Review and Apply make their live GitHub, calendar and provider reads once,
before taking any lock. Apply's locked step then only compares database facts
(acceptance, original operation, recovery pin, drain state, backup freshness and
use) against that observation, on its own connection. Each lock wait lasts at most five seconds; on expiry it refuses with `backup_continuation_busy`, changes nothing,
and logs the PostgreSQL lock holders as `continuation_lock_timeout`. That record
shows database holders only, not the holders' Python stacks.

An original that wrote to production and was rolled back can also continue.
When its automatic recovery failed determinately (status `fail` with a result,
never an unknown outcome), Review returns that recovery and Apply requeues it
once with a fresh attempt budget, archiving the failed attempt in
`previous_attempt` with the same receipt fields. The recovery redeploys only its
pinned artifact, with the recovery's own checks; it runs even while releases
are held, as automatic recovery does. Once the recovery has passed, Review
qualifies the original like a stopped one: the current release, window, plan
and target checks apply, and the restored deployment is accepted as the serving
baseline. A capture taken before the recovery finished is always retaken first.
A continued attempt that writes and fails again gets its own recovery.

When the original's verified infrastructure backup has expired or been
superseded, Review instead returns the release's backup operation, and Apply
requeues that backup for a fresh capture under the same acceptance, as for
generic web. After the fresh backup passes, the release worker continues the
original promotion with the same checks and receipt fields, carrying the backup
continuation's actor and reason.
Before the continued worker's first production write, it rechecks the accepted
versions and original physical target again. Once a write is marked, existing
unknown-effect reconciliation and protective recovery keep their own fences.

The same operation becomes pending with its original request, key and
authorization. Because it wrote nothing to production, it starts a fresh attempt
budget. It retains the complete failed operation and promotion in
`previous_attempt` and `previous_promotion`, together with the continuation
digest, authenticated actor, reason and time. The failed promotion record itself
is preserved. An interrupted response or repeated applied digest reads the same
receipt, including after completion, without queueing another attempt. Fresh
worker admission and existing unknown-effect reconciliation remain required;
continuation does not supply a new acceptance or caller promotion permission.
Only the exact failed promotion archived by this continuation is excluded from
backup consumption. Unrelated promotions retain their existing consumption and
delivery-failure reporting. An ordinary operation omits unused continuation
fields. Once Apply writes a receipt, a source image that predates this receipt
model cannot read that operation; service recovery must use an image compatible
with the retained receipt. This source delivery does not qualify an actual
continuation or a rollback to an older incompatible image.

`GET /v1/release-review` returns
`release_on_acceptance` (what the next acceptance would do), `live_site_url`,
and `release_run`, derived from the step operations, whose ids come from the
decision.

For an unfinished run, `blocked_reason` also explains locally recorded holds,
unpublished approval, a decision that no longer covers the product, unavailable
lane evidence, or changed testing/production versions. Waiting runs with a reason
display **Blocked**, while queued/running operations and their completed steps
remain visible. The page keeps refreshing so a lifted hold can resume its display.
These reads do not recompile the checklist, contact a provider, publish approval,
or authorize a release. Completed and stopped runs retain their recorded outcome
and failure details when a later hold or candidate change occurs.

Shared Odoo source changes use the detailed checklist coverage requirements
above. The Client cannot undo a live release; that is an admin rollback.

Direct deploys cannot change what a production lane runs. The generic-web
deploy, VeriReel prod-deploy, and Odoo target-replacement apply routes, and the
worker that runs queued target replacements, refuse a production artifact other
than the recorded one with `409 promotion_required` before any provider call.
They can still redeploy the current artifact, for example after a settings
change. A new release goes through promotion, which carries this gate and the
backup gate; rollback stays the recovery path. Only a product recorded as
`prelaunch` with explicit authority retains its separate existing exemption.
It is not required by the qualified accepted first Odoo release above. That
release initializes production inside the gated operation; it needs no separate
pre-release deployment or baseline. Missing records alone never prove absence:
the metadata, physical storage, ownership, use and provider checks still qualify
the exact target. Source delivery does not create acceptance or activate a
product. Same-candidate redeploy restart qualification remains specific to
generic web.

Release decisions are persisted in `launchplane_release_review_decisions`, with
file storage reserved for tests and rehearsal. Deployments must migrate the
database before serving the new routes.

### Product issue release waits

The planning writer attaches a `release` pointer with `wait` or `create`,
using `--release-product`, `--release-commit` and `--release-next-action`.
It binds the first `--waiting-for` / `--ends-when` pair, shows the product and
source commit in the visible summary and preserves independent waits.

After a passed accepted forward release matches production, the completion
worker searches for that visible summary in repositories covered by the
product repository's existing planning authority. Full trusted wait records
remain authoritative. The required source commit must equal or precede the
released commit; another product or a later commit stays waiting. Failed runs,
temporary hotfix decisions and rollback runs do not resolve these waits.

Only the current production decision is rechecked, at thirty-minute intervals;
a changed production version is checked immediately. Historical release records remain settled. Search indexing is eventual:
a newly recorded or newly indexed wait is found on a later pass without a cutoff.
Incomplete search coverage and individual failures remain explicit and retryable;
independent repositories can progress. The adapter uses the existing GraphQL
reader and search pagination, without crawling every open issue or comment.

The configured planning token's provider-confirmed bot identity must already be
a trusted wait author before any comment is posted. Resolution records the
release evidence and conditional next action, then reuses status reconciliation.
It does not close the issue or claim production verification. Its marker applies
only to the previous wait state it observed, preserving a newer recorded wait;
selected states remain self-contained when copied by claim or status writers.
A later rollback does not retract a completed release event or its follow-up.
Update catalog readers and deploy the matching planning-package pin before
recording release pointers.
