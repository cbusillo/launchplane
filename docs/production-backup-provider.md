---
title: Shared Production Backup Provider
---

The shared provider captures a Proxmox guest snapshot and an independent PBS
backup from an exact production backup policy. Host, guest, storage, snapshot
prefix and retention come from revisioned Launchplane target/policy records.
Requests cannot override topology or skip either operation.

## Service contract

`POST /v1/production-backup-gates` accepts product, context, instance, promotion
action, backup record ID and timeout. It requires
`production_backup_gate.execute` for that exact scope, PostgreSQL, durable
authorization provenance, and `Idempotency-Key`. The service
resolves current typed authority and stores the exact binding in a durable
operation. The same caller/key and request reuses that operation even after
authority changes; changed requests conflict. New captures resolve current
authority. An accepted generic-web release can continue its unused, expired or
superseded capture, or a proved pre-capture failure, through reviewed
[backup continuation](release-review.md). It retains the operation and gate IDs
with complete prior evidence; the new snapshot and archive have their own
identities. Other requests cannot reuse backup record IDs for another capture.

The enqueue and cancel routes accept a bearer or OIDC caller, or a signed-in
browser session through the CSRF-checked browser-mutation dependency; terminal
agent tokens are refused. A caller needs exactly one matching managed rule,
except a signed-in admin, whose backup records a
`policy_administrator` grant that the worker re-checks against the active policy
before the capture's first effect. Launchplane's own worker queues a backup for
a Client's accepted release under a `client_release_acceptance` grant, which the
backup worker re-checks against the release decision; see
[release review](release-review.md#acceptance-starts-the-release).

The Director's authenticated `local_operator` may capture a production backup
without a managed rule. Its `director_backup_capture` provenance retains the
caller, exact lane, active authorization-policy revision/digest and timestamp.
The worker rechecks the active policy and the current configured Director
identity before provider effects, using the existing bootstrap or managed
service identity source. A removed or replaced identity refuses execution.
This permission applies only to the typed capture route. Restore, delete,
operation cancellation, retention edits and backup-gate record changes retain
their existing authorization requirements. Capture still enforces the current
backup policy, host boundary, both verified backups and policy-owned retention.
No credential, key, policy record or host configuration is created or changed.

`GET /v1/production-backup-gates/operations/{operation_id}` takes the same
product/context/instance as query parameters and requires
`production_backup_authority.read`. It returns status and bounded evidence,
without host coordinates, SSH material or raw provider output. Passing evidence
includes policy revision/digest, target record IDs/digests, snapshot identity,
PBS archive identity (including guest kind/ID), and timestamps. Host and storage
coordinates are not exposed.
A failed operation returns its error code and Launchplane's fixed description of
it (`error_description`, from
`control_plane/contracts/production_backup_failures.py`), never the provider's
message. The read also shows operations an older VeriReel driver path queued
without a shared-gate binding; those read as `backup_failed`, and only the
evidence keys the provider writes are returned.
Partial captures fail and retain the evidence already collected, with a bounded
error code. The worker persists capture intent and verified progress as it goes;
lease-expiry recovery retains that evidence and reports an unknown effect rather
than replaying a possibly completed host command.

`GET /v1/production-backup-gates/operations` lists retained operations for one
exact product/context/instance under the same backup-authority read permission.
Use `status=pass` to find successful recorded captures, with `limit` from 1 to
100. Results are newest-updated first and report `truncated` when the selected
scope has more records. The list uses the same bounded evidence projection as
the exact-operation read, adding operation creation/update/completion times and
`typed_binding` to distinguish shared typed captures from legacy operations.
Even an empty list retains its scope and request trace. It starts no capture
and contacts no provider.

Read current backup authority, capture-free preflight and successful operation
history separately. A historical pass is proof only of that recorded capture:
compare its typed policy/target
binding and both verified capture identities, and retain its timestamps. It
does not prove current snapshot/archive presence, restoration, promotion or
freshness for another release. Legacy operation evidence without a typed binding
does not satisfy typed rollout proof. An empty or truncated list never proves
that an omitted capture happened; keep missing proof explicit. The owning
rollout issue keeps the fleet census and dated qualification receipts.

`POST /v1/production-backup-gates/operations/{operation_id}/cancel` takes the
same scope query and a cancellation reason. It requires the capture action for
that scope and only cancels pending operations. The claim/cancel race is resolved
atomically; running captures cannot be cancelled through this route.

The shared operation uses schema version 3 of the existing backup-operation
record. It reuses the database queue, claims, heartbeats, authorization checks,
and atomic operation/evidence completion. Historical versions 1 and 2 retain
the legacy request contract. The existing `launchplane-verireel-workers`
service consumes typed captures and records failures for legacy operations without
executing their host commands. Its name, table and compatibility entrypoints stay
unchanged. No new worker service is needed.

Before each provider mutation, the worker rechecks authorization, lease loss,
and the exact policy/target binding. Missing, stale, retired or changed authority
blocks execution. An expired operation that entered the provider phase is not
automatically retried because its effect may be unknown.

The shared backup worker drains its admitted capture on SIGTERM, keeps renewing
its lease, commits the result, and claims no next capture. Compose allows 125
minutes for that drain, covering the request's two-hour maximum and completion.
Planned self-deployment now drains release effects before replacement through the
[durable service admission fence](release-review.md#a-control-plane-replacement-drains-release-effects-first).
The Compose grace remains protection for ordinary shutdown. A forced kill or
host loss produces `backup_effect_outcome_unknown`; the status read explains that the release is
stopped and the capture is not automatically retried. [Release review](release-review.md)
owns supported continuation and reconciliation of the original accepted run.

A database advisory lock covers capture and retention for the configured host,
guest kind and guest ID, across backup record IDs and worker replicas. A second
capture fails with `backup_source_busy` before host effects. After the first
operation is reconciled, a new capture uses a new backup record ID. The worker
checks the lock connection before effects and before completion; losing it fails
closed. Policies for one physical guest must use the same canonical host endpoint;
the lock does not resolve different IP/name aliases into physical identity.

## Host and credential prerequisites

A capture credential belongs to its exact host, SSH user, guest kind and ID,
PBS storage and snapshot prefix. A service-owned, create-only guest binding
references the existing private-key and host-verification secret IDs. It is a
typed, versioned metadata record in the secret audit store, with a deterministic
boundary ID and fixed service provenance. Neither key value nor ciphertext is
read or copied to create it. Existing secret records, bindings and encrypted
versions stay unchanged in `launchplane_worker`, with their original
`context_instance` custody and rotation scope. Older binaries can still parse
and use those records.

Startup reconciles missing guest bindings under the deployment and product
metadata locks. It seeds only unambiguous configured pairs against current
active policy and target records, skips invalid unrelated metadata, and never
reinterprets an already-bound key after a policy move. Accepted initial policy
application and the reviewed worker-binding control can seed later pairs in
those same transactions. The control's digest includes the selected lane's
policy/target revisions and relevant guest bindings; its optional
`promotion_action` selects an action when a lane has several capture boundaries.
A canonical pair still needs review/apply when the guest binding is missing.

The same control supports an endpoint-only transition after approved targets
change host or SSH username. It adds a successor binding to the same ordered
pair and custody only when guest kind, ID, storage and prefix stay identical,
and the destination has no different pair. Its digest and commit recheck the
current lane's authority and all relevant prior bindings under the metadata
lock. Startup and policy application never move an already-bound pair
automatically. Historical endpoint bindings remain aliases of the same guest
credential; no secret is copied or widened.

All products with an approved policy for the same complete boundary resolve the
one pinned pair. A product's old key remains on its old guest after its policy
moves; it cannot become a second candidate on the destination guest. A second
pair cannot displace an existing guest binding. Missing, disabled or conflicting
credentials refuse before SSH. The host boundary probe remains the final check
that the selected key reaches only the policy's guest, storage and prefix,
with restore disabled. Use one canonical endpoint for a physical guest. A new
storage or prefix is a new forced-command boundary, which needs its own
host-bound credential and reviewed enrollment; changing policy alone never
widens an existing key's host scope.

Rotate the existing named records through the original lane's managed-secret
workflow. The guest binding pins secret IDs, so new encrypted versions and
ordinary binding relabelling retain that scope. Product retirement preserves
only the pinned pair, explicitly lists it as retained and excludes it from the
plan's delete/disable effects. Retiring a product does not retire its guest's
backup authority, including a currently unused guest key. Retiring that guest's
credential remains a separate managed-secret action in its custody lane. Initial
key setup may precede policy activation, but capture needs both active authority
and a configured guest binding. Do not create a second pair for another product
on the same boundary. The worker ignores workstation keys and ambient SSH
configuration. The Linux worker keeps key material in anonymous memory-backed
files with mode 0600, exposes them to SSH through its own procfs descriptors, and
closes them on completion. It never writes the material to disk. A runtime
without Linux memfd support fails closed. Strict host-key checking stays enabled.

An admin must install the reviewed `scripts/proxmox-prod-gate-filter.sh` on
the bound host and pin its forced-command environment to one guest, storage and
snapshot prefix. `PROD_GATE_GUEST_KIND` selects `lxc` or `qemu`; the existing
`PROD_GATE_ALLOWED_CTID` variable carries the exact guest ID for either kind.
Existing snapshot-style settings remain supported.

Every filter installation must explicitly set `PROD_GATE_ALLOW_RESTORE`:
capture keys use `false`. If the setting is missing, all commands are refused,
so an incomplete upgrade fails during its initial probe.
The shared provider requires that capability in the boundary read and refuses a
key that also permits rollback or start. A separately approved legacy restore
key may set `PROD_GATE_ALLOW_RESTORE=true`; installing a new filter must preserve
that explicit setting when legacy restore access is intended. The shared capture
key must remain separate from such a restore key.

The worker first compares `launchplane-backup-boundary` with the Launchplane
binding, then requires the exact storage to report `pbs` and `active`. A storage
rename on only one side fails before capture. Older installed filters without
these reads fail closed and need a separately approved host update.

Snapshot prefixes are checked before SSH against the
[Proxmox snapshot-name format](https://github.com/proxmox/pve-common/blob/master/src/PVE/JSONSchema.pm):
a leading letter, letters/digits/underscore/hyphen thereafter, and enough room
for the timestamp/hash suffix within 40 characters. An unusable prefix makes the
authority read model invalid. Boundary and storage metadata use stdout only;
vzdump's archive identity may come from its stderr log.

The filter permits storage status for its bound destination and backup listing
for its bound guest. Other storage, guest, content type, shell commands and
multiline commands remain denied. Storage commands follow the
[Proxmox CLI contract](https://github.com/proxmox/pve-docs/blob/master/generated/pvesm.1-synopsis.adoc).

## Evidence and rollout

### Reading lane readiness

The installed Launchplane skill exposes the current policy/target read and
capture-free qualification as bounded commands. Replace the skill path and
scope placeholders with the installed skill location and recorded lane:

```bash
uv run <launchplane-skill>/scripts/launchplane-write-action.py \
  production-backup-authority-read --product PRODUCT --context CONTEXT \
  --instance prod --promotion-action ACTION
uv run <launchplane-skill>/scripts/launchplane-write-action.py \
  production-backup-preflight-read --product PRODUCT --context CONTEXT \
  --instance prod --promotion-action ACTION
```

The [qualification contract](#reusing-stored-worker-credentials-and-checking-without-capture)
below describes the result fields. Neither command enumerates products or
supplies real backup/release proof. A
`backup_preflight_unavailable` response does not identify the missing
prerequisite or establish that a new credential is needed. The
[rollout evidence](https://github.com/cbusillo/launchplane/issues/2309)
keeps dated qualification receipts and links to actual capture/release proof;
it does not replace current service records or a complete lane inventory.

### Capture evidence

Capture creates and reads back the named snapshot, then requires successful
`vzdump` completion and the exact reported archive in the bound storage's backup
listing. This proves capture and presence; it is not a full restore test or a
PBS datastore-wide verification job. Driver-specific logical backup verification
and recovery exercises remain separate evidence.

Snapshot pruning runs only after both captures pass. It retains the highest
count among all active policies for the guest kind, ID and prefix across host
names, including policies awaiting review renewal. This protects historical
endpoint aliases during target changes. Different hosts reusing a guest ID can
therefore retain extra snapshots; credential selection still requires the
complete pinned boundary. Each deletion holds a backup-authority read guard
while recomputing the floor, so policy changes cannot race a prune.
Backup-policy writers take their matching lock before the general
product-authority lock; a slow delete does not hold that general lock. Operation
progress and lease checks run before the retention guard. It removes only names
matching this provider's configured prefix and timestamp/hash format, preserves
the just-created snapshot, and retains at least one snapshot even when retention
is zero. Existing snapshots outside that format are kept. Retention failure is
recorded separately with a bounded error code and does not invalidate a verified
capture when the worker can commit its result; authority or lease loss stops
further deletion. A worker crash or expired lease still fails closed, including
during retention. Saved verified-capture evidence remains available for admin
reconciliation; recovery does not automatically authorize a promotion.

Deploying this code does not install host filters, grant access, create secret
bindings, or activate a backup policy. Each product's activation and live proof
remain separate rollout steps. Product repositories pass no provider topology.

## Promotion enforcement

Status: transitional. The reusable promotion workflows below are called from
product repositories, which [DIRECTION.md](../DIRECTION.md) retires. They stay
until promotion runs from Launchplane itself (#2682 for the CM website, #2792
for generic-web) and #2606 deletes the call-in path; the gate itself stays.

The Launchplane reusable Odoo and generic-web promotion workflows first enforce
the current release-review requirement, then enqueue the shared capture and
poll the same idempotent request until it completes. The service checks release
approval again before deployment. A prelaunch product whose review explicitly
says `required=false` follows the service's existing exemption; absent review
metadata does not grant it.
Failure or cancellation stops the workflow before promotion. Generic-web reads
the production context from the current product profile. Odoo's thin workflow
then sends `run.infrastructure_backup_record_id`; Launchplane resolves the
accepted testing artifact, checks the infrastructure evidence, captures the
logical database/filestore backup, and promotes. The direct Odoo promotion route
requires both its logical `backup_record_id` and
`infrastructure_backup_record_id`.

Both Odoo routes use the policy action `odoo_prod_promotion_run.execute`;
generic-web uses `generic_web_prod_promotion.execute`. These are server-owned
policy selectors, independent of the action authorizing each HTTP entrypoint.
Driver metadata exposes that selector as `production_backup_action` for policy
preparation, environment status and operational readiness. Generic-web workflow
dispatch uses the generic-web execution selector, not its dispatch permission.
The generic-web `backup_required` field only accepts `true`, and its
`backup_record_id` must identify the completed shared capture. Supplying a
legacy backup record or a caller-authored evidence map cannot satisfy this gate.

Every live entrypoint requires a successful worker operation and matching
backup record for the exact product, context and instance. It compares the
saved policy and both target revisions/digests with current authority, requires
both verified capture identities, and applies each policy's evidence-age limit.
Set the snapshot freshness budget to cover the independent PBS capture, queue
delays and any driver-specific logical backup before deployment starts. Each
age is measured from that operation's own completion time; completing PBS does
not reset the snapshot clock. Size the policy from observed backup durations.
Missing, failed, partial, stale, future-dated, mismatched or superseded evidence
refuses deployment. Promotion records retain the infrastructure backup and
operation IDs plus exact policy/target evidence. An accepted in-place Odoo
release names this capture as its backup gate and takes no logical backup. Odoo
releases that still take one keep its evidence in the same record and prefix the
additional infrastructure evidence keys.

Deployment holds the same canonical guest lock as capture and retention. Current
authority, evidence age and capture supersession are checked under that lock
before the first provider effect. A durable pending promotion reserves the capture
under that lock; another promotion cannot reuse it, including after a crash or
failed attempt. Promotion IDs include a unique component so same-second attempts
cannot overwrite this evidence. Subsequent checkpoints verify the lock;
the admitted evidence remains bound for the rest of that promotion, including
Odoo module updates. An elapsed freshness limit or a later policy edit must not
interrupt a promotion after its image has changed. Existing execution-authorization
and operation-lease checks remain independent. Lock loss before the first effect
refuses deployment. If the lock connection is lost after effects start, the
admitted deployment finishes and retains its actual deployment, health, inventory
and release-tuple results. A warning and promotion evidence record
`source_lock_status=lost_after_effect` with the observation time; this is not a
claim that lock protection remained intact. A new promotion still needs a fresh
admission check.
A subsequent verified capture can have pruned an earlier snapshot, so earlier
evidence cannot authorize a new promotion. A capture refused before verification,
including a source-lock refusal during promotion, cannot prune the selected
snapshot and does not invalidate the in-flight promotion. Other host/name aliases
and legacy commands remain outside this lock, as described above.

Serialize the whole capture/logical-backup/promotion sequence for products that
share a guest. The lock covers each capture and deployment; it does not queue
the intervening Odoo logical backup. An overlapping capture can supersede the
first product's evidence even when retention has not yet removed its snapshot.
That conservative refusal requires a new capture after the other promotion
finishes; do not run competing retry loops for tenants on one guest.

An exception after admission marks the promotion failed and retains its backup
reservation. Evidence distinguishes `provider_effects_status=not_started` from
`unknown_after_failure`; a failed attempt after effects does not prove the
provider rolled back. A process crash or unavailable database can still leave
the durable pending record for reconciliation. Neither state permits capture
reuse.

A generic-web dry run creates no backup. Without a supplied capture it reports
backup status `pending` with `required=true`; a successful dry run never provides
production backup proof. Live calls cannot use dry-run evidence to bypass the
gate.

Existing workflow callers require `production_backup_gate.execute` for the
exact production scope. Release-review
reads use an existing promotion grant covering both testing and prod in the
lane's context, or `product_profile.read` for the product in the Launchplane
context. Generic-web's workflow also uses that product-profile read capability
to resolve its lane. No grants are
created by deployment. Older workflow pins or missing policies/evidence fail
closed; enforcement applies to every Odoo and generic-web testing-to-production
promotion, including products awaiting their own activation.

Workers that cannot read schema-v3 operations must never receive them. Do not
run legacy and shared backup flows for the same guest; the shared source lock
does not control legacy host commands.

## Reusing stored worker credentials and checking without capture

Production → Actions → **Production backup credentials** reads only configured
`launchplane_worker` binding metadata stored exactly for that product's lane.
Select the existing capture SSH credential and host verification binding, then
**Preview credential bindings** and **Use these existing credentials**. This
renames those binding references to the shared worker's expected names; it does
not decrypt, copy, rotate or create a secret/version, change the host, or deliver
anything to the application. The encrypted record remains the single source.

The metadata GET is `/v1/products/{product}/environments/prod/backup-worker-bindings`;
its `/apply` POST uses existing `product_config.plan`/`product_config.apply`
authority, a reviewed metadata digest and atomic idempotency receipt. Rotation,
binding collisions, disabled/non-worker/non-lane sources and changes before
commit refuse. If a response is lost, retain the original request/key and use
**Retry original credential rebinding**; a fresh request is not a recovery path.

**Check capture boundary and PBS** calls
`GET /v1/production-backup-authority/preflight` with product, context, instance
and promotion action, under existing `production_backup_authority.read`.
Launchplane internally resolves the pinned guest capture credentials and
runs only `launchplane-backup-boundary` and the bound `pvesm status` check.
The response reports policy revision, exact capture-only boundary agreement and
active PBS reachability, without coordinates or credential/provider output.
Authority and credential metadata are rechecked after the reads. It creates no
capture operation, snapshot, archive, retention change or promotion evidence.
This checks the service execution surface using the shared resolver/provider;
separately confirm the installed backup worker's revision before real capture.
In helper output, policy readiness requires `result.ready=true`; capture-free
qualification requires `result.status=pass`, `result.boundary_status=match_capture_only`,
`result.storage_status=active_pbs` and `result.capture_started=false`.
A successful helper invocation alone does not establish readiness.

The typed policy and targets already supply the host/login/guest/storage tuple,
snapshot prefix and retention. Do not create generic topology environment keys
from retired product-prefixed settings. Legacy settings can be retired only
after their consumer/parity evidence is accounted for by the owning rollout.

## Review a proposed backup policy

Backup authority proposals use the existing privileged-policy proposal lifecycle,
with descriptor `production-backup-policy`. An agent posts a private envelope to
`POST /v1/agent/privileged-operations/plans`: `source_event_id`, `descriptor_id`,
and `request` containing `authority` (the existing backup authority envelope with
`mode: dry_run` and no reviewed digest), `reason`, and optional `related_issue`.
Reuse the same source event and identical payload after an interrupted response.
A changed payload conflicts. No backup authority record changes at submission.
The service runs the dry run and saves its exact authority digest in the pending
record; the agent cannot provide the pinned digest.

The proposal response supplies a stable `review_path` on the product's production
Actions page, including its proposal ID. An authenticated agent needs existing
`production_backup_authority.plan` or write authority for that exact lane.
No new policy grant is installed by this feature. The existing
`privileged-policy-propose` helper must support this descriptor before using it;
the service schema is the input authority.

The Director opens that link on any tab or device. The card reads pending records
from the service and shows snapshot retention, snapshot and independent-backup
freshness, the policy revision and review date. It explains the whole-guest scope.
There is no upload, local proposal storage, manual dry run, or digest comparison.
`GET /v1/production-backup-authority/proposals` requires backup read authority and
an exact product/context/instance. Its allowlisted projection contains no host,
login, guest ID, storage ID, private request, or free-text preparation reason.
The generic privileged-operation raw-detail and transition routes refuse this
descriptor; its product card owns review and decisions.

Pending reads recheck the pinned plan against current backup authority and the
policy and target protection review windows, using the decision's qualification.
A stale or unavailable plan disables approval and explains why on the card;
decline and historical records keep their existing rules. Reads write no
decision, authority or lifecycle event. The decision and worker still recheck
independently; this adds no proposal-age expiry.

Preparation checks that the policy selector belongs to a current production
promotion's backup guard, not merely an advertised authorization action. Review
also checks that relationship for historical proposals. An applied policy for
another selector remains an applied historical record, with its decision and
values unchanged; its card warns that it does not establish current protection.
Status and readiness resolve only the selectors the guards consume.

Approvals and policies do not migrate between selectors. The exact policy
consumed by the guard must be applied before dependent credential binding or
capture; policy application alone does not establish release readiness.

**Approve** and **Decline** send only the proposal ID, decision and stable source
event to `/v1/production-backup-authority/proposals/{operation_id}/decision`.
Decisions require a signed-in administrator, CSRF/origin validation, current
lane write authority and immutable-ID approval provenance. An administrator named
by the active policy uses that existing authority without an additional lane rule;
other administrators require one exact managed GitHub-ID lane rule. Unrelated
policy changes do not invalidate a pending backup proposal or that administrator's
approval. The worker rechecks administrator membership before saving, including
inside the atomic authority write. A lost approval permission is reported as an
authorization refusal, separately from a changed backup plan. The proposer
can never decide a proposal or use its `local_operator` credentials to apply backup
authority directly. Decline persists cancellation. Approval rechecks the pinned
plan and records the human decision. The existing privileged-operation worker
then rechecks the human's current authority and the exact plan before an atomic
backup-record write, with a stable per-proposal idempotency receipt for recovery.
A changed record or permission refuses application. Shared targets can be reused
without rewriting them; revising one through a single-product proposal refuses
when another active product policy uses it.

Approval starts no capture, restore or release and changes no credential or host
configuration. Existing capture qualification and accepted-release gates still
apply. The separate testing-client delivery file supplies a recipient public key
and binds an encrypted delivery destination; it is not a backup-policy proposal.

Agents read proposal status through the same exact-lane proposal list, or replay
the identical submission when its response was interrupted. The generic
privileged-operation agent-summary route is reserved for its generic descriptors;
the proposal helper does not poll it for backup proposals.

## Capture-free proposal qualification

`GET /v1/production-backup-authority` also returns the selected policy as
`policy_configuration`, without provider coordinates or credentials, so a
proposal can reuse current target IDs and retention rather than reconstructing
configuration from documentation. Existing names-only helpers may omit this
field from their public projection.

`GET /v1/production-backup-authority/preflight` accepts an optional
`proposal_id` for a saved pending backup-policy proposal. It verifies that the
proposal belongs to the requested production lane, remains current, and has
unchanged planning evidence, then resolves its proposed guest credentials.
Only the Director’s authenticated agents and admins can qualify pending
proposals; other callers retain qualification of their active policies.
It executes only the boundary read and exact PBS storage-status check. It
neither captures nor approves nor applies the policy. Its response reports the
proposed policy revision, opaque `credential_binding_id` and
`capture_started: false`; mismatched or stale
proposals refuse. Without a proposal ID, the route qualifies active authority.

## Capture key generation

When a separately approved guest has no capture credential, the existing
backup-worker-bindings `/apply` route accepts `generate_capture_key: true`
instead of binding references. This includes a lane whose active policy moved
to a new guest: generation then also retires the lane's unused pairs. It uses
the same scoped `product_config.plan` and `product_config.apply` authority, and
still refuses terminal read identities.
Creating live-site credentials remains a Director stop boundary; an authorized
API caller is not evidence of that decision.

Supply a concrete reason, the lane's promotion action, and `known_hosts` with
one public host key independently verified through existing administrator
access. The host field must name only the active approved target's exact host;
wildcards, aliases, additional lines and key options are refused. No host is
contacted by generation. Policy and target records must be active and current.
The dry run generates no key and binds its digest to the profile, worker
metadata, guest enrollments, policy/target revisions and exact public request.

After review, apply with that digest and an original idempotency key. Launchplane
generates an ED25519 key in server memory and encrypts its private half directly
into `launchplane_worker`, `context_instance` custody for the product's recorded
production lane. The host pin, both generic worker bindings, complete guest pin
and public-only success receipt commit together. Each generated pair is named for
its guest boundary and pinned to that one guest, storage and snapshot prefix.

Generation retires each of the lane's current pairs whose pins no active policy
of any product names any more; a pair another policy still uses stays. An
endpoint-only move to a guest a pair is already pinned to refuses: rebind that
pair instead. Retiring disables the pair's records and bindings in the same
commit, so its old guest pins can no longer resolve a key. The dry run and
apply report the retired credential names, the public fingerprint of retired
generated keys, and the old guests in `retired_credentials`,
`retired_capture_keys` and `retired_guest_boundaries`: remove that key's
forced-command line from those guests' hosts through the host-admin path.
Moving back to a guest whose generated pair was retired generates a new key
into that pair under its existing pin. An already enrolled guest must reuse its
pinned pair, and a pair cannot be bound to another guest. There is no
private-key input, file, download, application delivery or plaintext readback.
The key uses cryptography's [OpenSSH serialization](https://cryptography.io/en/stable/hazmat/primitives/asymmetric/serialization/).

Use the catalog's installed bounded `launchplane-write-action.py` helper with
the existing private configuration for `LAUNCHPLANE_LOCAL_OPERATOR_TOKEN`.
It calls the deployed service and owns configuration, transport, saved review
and uncertainty handling:

```sh
uv run /installed/catalog/skills/launchplane/scripts/launchplane-write-action.py \
  backup-worker-bindings-dry-run --product example-product --context example --instance prod \
  --generate-capture-key --known-hosts-file /private/capture-host.known_hosts \
  --promotion-action PROMOTION_ACTION --reason REASON --idempotency-key ORIGINAL_KEY \
  > /private/capture-review.json
uv run /installed/catalog/skills/launchplane/scripts/launchplane-write-action.py \
  backup-worker-bindings-apply --product example-product --context example --instance prod \
  --generate-capture-key --known-hosts-file /private/capture-host.known_hosts \
  --promotion-action PROMOTION_ACTION --reason REASON --idempotency-key ORIGINAL_KEY \
  --reviewed-dry-run --dry-run-evidence-file /private/capture-review.json \
  --expected-plan-digest REVIEWED_DIGEST
uv run /installed/catalog/skills/launchplane/scripts/launchplane-write-action.py \
  backup-worker-bindings-read --product example-product --context example --instance prod \
  --include-public-key
```

The pin file contains only the independently verified public known-hosts entry.
Generation refuses private-key files and mixed binding-reference inputs. The
helper supplies an empty `bindings` map. Apply returns the public key, its
OpenSSH SHA256 fingerprint, boundary and binding identifiers, and plan metadata.
Successful apply also independently reads the canonical references back.
The explicit metadata read supplies `generated_capture_keys` for the currently
configured key version without decrypting it. A lost response is recovered by
readback and replay of the unchanged request, pin file, digest and original key,
never by generating another pair. See the
[bounded caller contract](https://github.com/cbusillo/codex-skills/blob/main/skills/launchplane/references/write-action-helper-contract.md#backup-worker-references-and-capture-free-preflight).
Existing rebinding receipts retain their pre-generation request fingerprint, so
an original-key retry across this service upgrade still replays without writes.

Enroll only that public half through the separately approved host-admin path,
using a per-guest forced command with restore, shell and forwarding disabled.
Record custody locations and purpose in the private credentials index. Then
review/apply/read back the existing binding control and run capture-free
preflight. Generation and binding never prove host restrictions or active PBS;
require `match_capture_only`, `active_pbs` and `capture_started=false` from the
preflight before claiming qualification. No capture, restore, deploy or
promotion is started by any setup mode.
