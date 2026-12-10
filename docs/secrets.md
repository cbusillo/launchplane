---
title: Secrets
---

## Purpose

- Define the control-plane-owned secret contract for deploy and admin
  workflows.

## Client credential input

The same form also accepts the Director's service-owned artifact scan credential
at the [artifact credential path](artifact-security.md#verified-artifact-scanning).
That fixed service request writes the managed-secret bindings directly; the
product-requested Client flow below remains a submission for admin application.

The Director's same write-only form also prepares the existing onboarding App
and trusted-maintenance credentials for service adoption. Select product
`launchplane` and environment `onboarding_github_app` or
`trusted_maintenance_webhook` at `/ui/owner-secrets`. The first stores only
`private_key`; the second stores only `webhook_secret`. Each creates a separate
write-only, context-scoped binding in its named integration, context
`launchplane`, with no instance. The current DB policy must identify the signed-in
human as an administrator, both when reading the form and at the atomic write.
The private-key field preserves pasted line breaks and masks its text while entered.
Its purpose is reserved: Delivery App configuration and credential resolution
refuse the onboarding integration, even if it has a configured private key.
Other humans, workflows and agents cannot submit through this form. Request
revisions bind the exact purpose and current secret version; stale submissions
write nothing. No secret value is returned, added to a runtime environment, or
delivered to an application.

Enter only an independently held original through the signed-in form. Agents
must not retrieve an Actions/host copy or supply a value. This preparation does
not change the existing onboarding workflow or trusted-maintenance receiver,
mint a token, update an installation, or re-register a webhook. Their current
Actions and host inputs remain required until the record-backed consumers are
delivered and qualified under [the migration issue](https://github.com/cbusillo/launchplane/issues/3511).
The App selector can be recorded separately as the declared non-secret service
setting `LAUNCHPLANE_ONBOARDING_GITHUB_APP_CLIENT_ID`; use the exact existing
selector, not a different App. If independent custody is unavailable, retain
the existing inputs and resolve the migration path on that issue.

An admin can request a credential by setting `owner_input` on one managed-secret
requirement in the stored product profile. It contains a human-readable `label` and
`instructions` and requires an explicit product context. An optional instance
restricts it to one environment; a context request shares one submission across
the profile's named environments in that context, which the form lists. Omitted input
declarations grant no submission surface. Real account names and provider details
belong in these records, not application defaults.

The named Client signs in with GitHub at
`/ui/owner-secrets?product=PRODUCT&environment=ENVIRONMENT`. The page reads
`GET /v1/owner-secret-inputs` and submits one write-only value to
`POST /v1/owner-secret-inputs/submit`. The service checks the immutable Client id,
the current request revision (including its environment set), CSRF, database storage and encryption availability.
The password input is cleared before dispatch and on unmount; responses contain
only request metadata and a receipt. Admins with product-profile read access
can inspect receipts but cannot submit as the Client.

Submissions reuse managed-secret encryption and atomic authority bundles, under
the `owner_secret_submission` integration with **no secret bindings**. The profile
that authorized the submission is checked under the product lock during commit.
A changed Client or request cannot produce a stale authorized write. No runtime
environment, active runtime secret, provider target, or deployment changes.

An admin separately selects the saved submission in the environment's Managed
secrets form. The existing product-config dry-run/apply route accepts
`owner_submission_version_id` instead of a plaintext `value`. It resolves only the
current version for the exact product, environment, declared binding and Client,
after admin authorization. Normal matching dry-run, confirmation, idempotency
and runtime key-safety checks still apply. Application copies the value to a
separate runtime secret; a later Client submission cannot rotate that active value.
Changing the profile during application aborts the atomic write. Live-target sync
and actual application verification remain separate admin work.

An exact retry of a completed application replays its stored receipt before
resolving the submitted credential. Client replacement or encryption-key retirement
cannot strand a credential-reference-only request after a lost apply response.

This is credential input, not a Client operational role or a release decision.
Product-profile write authority still controls which inputs are requested.

The receipt follows the submission audit event through recorded key re-encryption
events. Re-encryption changes the encrypted version without changing who supplied
the value or the displayed receipt time. Superseded requests remain encrypted
history and are not runtime-bound; automatic removal of retained secret history is
not part of this input flow.

## Runner lifecycle App credential

The Director alone pastes the independently held runner lifecycle App private
key into `/ui/owner-secrets?product=launchplane&environment=runner_lifecycle_github_app`.
The existing masked multiline input preserves internal line breaks, clears
before submission and returns only a receipt. The purpose/integration is
`runner_lifecycle_github_app`, binding and name `private_key`, context
`launchplane`, no instance. Current DB administrator checks, encrypted versions,
atomic writes and stale-request protection are the same as the onboarding input.
Agents never retrieve, copy or supply this key. It is excluded from Delivery
App selection and is never delivered to a product or runner host.

The non-secret numeric App ID and client ID are declared service runtime values
`LAUNCHPLANE_RUNNER_LIFECYCLE_GITHUB_APP_ID` and
`LAUNCHPLANE_RUNNER_LIFECYCLE_GITHUB_APP_CLIENT_ID`, written through
[service runtime settings](service-runtime-settings.md). Both must match the
App returned by GitHub before an installation token can be issued.

The protected Runner Lane Lifecycle workflow uses
`POST /v1/service/runner-lanes/operation` for inventory, active-run safety reads,
registration-token requests and retirement. It reuses its existing
`runner_lane_registration_audit.write` authorization and remains limited to the
direct lifecycle workflow with a branch ref and manual dispatch. Other callers
with `runner_lane_inventory.read` can request inventory only. No new workflow
grant is needed. Browser calls retain CSRF validation.

Launchplane resolves the target's immutable repository and account IDs from
tracked repository inventory, verifies the App, client ID, installation account,
accepted permissions and suspension state, and requests exactly one repository
with Administration write, Actions read and Metadata read. It verifies the issued
repository, permission ceiling and expiry and revokes the installation token
after use, including failures. A failed revocation preserves the provider
operation's actual outcome, emits a value-free warning and returns
`credential_revoked: false`; expiry remains the final credential limit. Even an all-repository installation never creates
an all-repository token. Only ephemeral runner registration configuration can
reach the authorized workflow; the App key and installation token stay inside
the service. Responses are not cacheable and provider diagnostics are scrubbed.
The existing local host/filesystem, dry-run, active-run and audit checks remain.

An untracked target first uses the existing repository inventory dry-run/apply
path described in [operations](operations.md#repository-inventory).
Credential failures report only their stage (`repository_inventory`, `identity`
or `token_mint`), HTTP status, error code and trace ID. Provider text and secret
values are never included in those diagnostics.

The workflow no longer reads `LAUNCHPLANE_RUNNER_REGISTRATION_GITHUB_TOKEN`.
Keep that obsolete secret intact until the Director separately checks its
remaining consumers and deletes/revokes it. First qualification after human key
entry is a read-only inventory request, with a value-free receipt, not a runner
registration or retirement.

## NPMplus API credentials

The Director enters the independently held existing NPMplus identity and secret
in the existing masked, write-only form at
`/ui/owner-secrets?product=launchplane&environment=launchplane_service`, or
authorizes the agent to fill the absent slots through the
[fixed service input](#preview-wildcard-dns-credential).
This fixed request exposes only `LAUNCHPLANE_NPMPLUS_IDENTITY` and
`LAUNCHPLANE_NPMPLUS_SECRET`. Each writes its same-named context-scoped binding
in `launchplane_service`, context `launchplane`, no instance. Current database
administrator checks, stale-request checks, encryption and atomic writes remain
the same as the other service inputs. Apart from a Director-authorized in-memory
transfer from the infra original, agents never retrieve or relay either value. The separate `preview_dns_cloudflare` purpose is unchanged.

The non-secret `LAUNCHPLANE_NPMPLUS_BASE_URL` belongs in the exact service
runtime record, written through [service runtime settings](service-runtime-settings.md).
It accepts HTTP(S) endpoints without user information, query or fragment.
The service reader and private-health transport use that record, with no
environment fallback; managed credentials are excluded from product rendering.

The deployment workflow does not seed these settings and leaves existing host
copies in place, so an image rollback to a build from before this switch reads
them exactly as it did. It never deletes them automatically. Keep the GitHub copies
until the migration's supported default readback and rollback proof are complete;
Chris alone deletes the obsolete GitHub copies by hand. The migration's remaining
proof and next actor stay on [launchplane#3510](https://github.com/cbusillo/launchplane/issues/3510).

## Preview wildcard DNS credential

The Director enters the preview-zone-scoped Cloudflare DNS-edit token in the
existing signed-in write-only form at
`/ui/owner-secrets?product=launchplane&environment=preview_dns_cloudflare`.
The purpose/integration is `preview_dns_cloudflare`, binding and secret name
`api_token`, context `launchplane`, with no instance. The same encrypted version,
request revision, administrator check and atomic write apply. Agents handle only
readiness, secret IDs and version IDs during ordinary planning; they never ask
for the value in a message. Entry does not prove the provider permissions;
confirm entry with the Director before executing the first product setup unless
the Director has explicitly authorized a bounded transfer instead.

For an explicitly authorized initial transfer, the Director's authenticated
agent can fill this same absent slot through `POST /v1/product-config/apply`:
product and context `launchplane`, no instance, exactly one supplied context
secret with integration `preview_dns_cloudflare`, name and binding `api_token`.
Each NPMplus API credential slot uses the same input, one request per slot, with
integration `launchplane_service` and its own name as the binding.
Existing `product_config.plan` and `product_config.apply` authorization, matching
dry-run, idempotency and atomic encryption apply. This fixed service input needs
no product profile. Mixed runtime bundles, other purposes and Client agents do
not gain this path. A filled slot refuses another write; use the existing
signed-in form for rotation. A completed original-key retry replays its receipt.
Any explicitly authorized transfer keeps the value in private stdin or memory
and reads back metadata only; this API does not itself authorize source access.

Only the service's product wildcard create resolves this purpose. It is separate
from NPMplus API authentication and application runtime bindings. It is never
synced into an app or copied to host configuration. NPMplus receives the token
in its existing DNS-01 quick-certificate create request and owns certificate
renewal, including its existing retained certificate credential and renewal
input. Rotating the Launchplane version alone does not update that provider
credential; qualify provider renewal before revoking a token it still uses.
Launchplane retains no provider credential response or diagnostic text.
The [ingress driver contract](driver-development.md#preview-wildcard-creation)
owns planning, pinned-version application and unknown-effect reconciliation.

## Odoo diagnostic identities

Non-production Odoo mail-status, company-calendar and import-status reads use
one dedicated service identity from the `odoo_diagnostics` managed-secret
integration. They never authenticate using `ODOO_ADMIN_PASSWORD`, a restored
person's login, or a walkthrough task account. Anonymous runtime health and
runtime-log reads do not require this identity. Production (`prod` stable
runtime) retains its existing bootstrap-admin authentication until a separate
production migration is authorized.

For a stable testing lane, store exactly one configured
`ODOO_DIAGNOSTIC_IDENTITY` binding in that integration, with both binding and
secret record scoped to the exact `context_instance`. For a preview, use its
product's configured preview context, scope `context`, empty stored instance,
and the fixed secret name `preview-` followed by the exact runtime instance.
Each preview has its own encrypted record: this is an exact named lookup,
never context-secret inheritance. Stable records use the fixed name `lane-`
followed by their exact instance. Its encrypted value is a JSON object with `product`,
`context`, `instance`, `database`, `login`, `password`, and numeric `user_id`.
The first four fields must match the selected runtime and its actual running
database. `login` must name the separate service account; `admin`, the built-in
system/administrator user IDs, and empty credentials are refused. The returned
Odoo session UID must equal `user_id` before any diagnostic model is read.
No account or password is created, reset or copied by a diagnostic read.

This reuses existing encrypted secret records and the supported product-config
dry-run/apply API (`POST /v1/product-config/apply`). An activation session supplies
the exact owned product/context/instance, a reason, and a secret entry with
`scope="context_instance"`, `integration="odoo_diagnostics"`, the fixed
`name="lane-<instance>"`, `binding_key="ODOO_DIAGNOSTIC_IDENTITY"`, and the JSON string as `value`.
Recording these service credentials requires existing authorized admin authority
(a signed-in GitHub admin or `local_admin` identity). A workflow or
`local_operator` cannot write this integration, including through a mixed bundle
or a stable lane. Existing plan authority still covers inert dry runs; no grant
is added. Admin writes require a reason, idempotency and the matching dry-run.
Each preview must have independently provisioned credentials: never reuse a
stable lane or another preview password, even when a restored database already
contains that account. The preview runs PR code and receives this credential
during authentication. Provisioning and that separation are checked by the
existing operational activation session.
For previews, omit the top-level instance, use scope `context` and the fixed
preview secret name above. The existing signed-in admin path supports this
service-only write even when the preview context has no stable profile lane.
It requires exclusive current product ownership of that preview context,
rechecked at commit, and refuses runtime settings, other integrations, provider
adoption and copies. Existing caller authorization still applies; this adds no
agent or workflow rule. A denial stays with that identity; do not select another
credential or workflow to carry it.
Use the existing matching dry-run, apply confirmation and idempotency contract;
keep the request body private. This is a service-purpose secret, separate from
`runtime_environment`: do not sync it to the application, put it in host env,
export it, or copy a production credential. The readers consume it internally
under their existing read authorization; no new action or grant is installed.
This source contract does not provision an account or expand the walkthrough
execution rule. Real account provisioning and activation remain the existing
operational work, which must establish the service account's read permissions
for mail status, company calendars and the bounded import parameters.

Global/context inheritance, another lane's records, disabled or ambiguous
bindings, mismatched versions/payloads, and undecryptable values are unavailable;
none selects an admin fallback. Mail and import APIs return HTTP 503 with
`odoo_diagnostic_identity_unavailable` when the selected identity is unavailable
or Odoo authentication fails or returns another UID. A failed login establishes
no session to destroy; logout is attempted for a positive but unexpected UID.
Logout transport failure does not replace that identity refusal. Authentication
transport errors retain their own codes. Odoo RPC/server or malformed-envelope
refusals remain unavailable; that result alone does not prove bad credentials.
Calendar reads refuse and the release-window reader
continues to hold a release when its calendar is unavailable. Responses and
exceptions contain no secret payload, and mail text redacts both diagnostic and
legacy bootstrap passwords. Existing HTTPS/domain, container image and runtime
identity checks remain required before authentication, with session destruction
after model reads or an unexpected authenticated UID.

Rotate through the same governed secret path, reusing the fixed lane or preview
name and binding key. Stable API writes reject a different name; stray records
under other names are ignored, so the fixed-name write remains the recovery path.
Duplicate bindings of the selected record are unavailable. Existing disabled
records are also unavailable. After a testing restore,
the operational session must verify or reactivate its separate service account
and exact database binding. Preserve restored people's passwords. For rollback,
retain the encrypted record until its operational session no longer needs it.
Destroying a preview does not delete its managed-secret history. Reusing the
same preview instance/database reuses that lane binding; verify or rotate it
before diagnostics as part of activation. Automatic credential retirement is
not performed by these readers. For a source rollback,
older reader code uses the bootstrap binding and may be unable to authenticate
against a preserved restored login. Do not solve that by changing the login.

## Odoo config-parameter reference agreement

For a new private testing integration, an admin uses the product setup's
**Declare managed-secret fields**, then the testing lane's **Managed secrets**.
The **Use a secret in Odoo** review names the required neutral binding when the
field is missing. Declare that exact name under `runtime_environment`, for
the exact context and testing instance. Enter the value only in the write-only
field and explicitly choose **Independent testing credential** after verifying
the provider account cannot affect any live business system. The normal secret
dry-run, re-entry and apply retain only encrypted storage and redacted evidence.
No product code, per-integration field catalog or product PR is needed.

Provider qualification remains separate. The lane must have an explicit
`dev_store` integration allowance with evidence of its independently isolated
test account. The testing lane's **Testing integration allowances** panel reviews
and saves that allowance through the existing service, preserving the other
allowances. If the review would change another allowance, the panel requires a
fresh read and review. It retains the original metadata request and operation key after an
uncertain response, including after reload. A testing class or an
allowance cannot make a live-capable key safe. Launchplane cannot inspect the
provider's permissions; the admin verifies them before entry. `pre_live` and
`read_only_source` do not qualify a private printing/test-account reference.

The panel reviews and saves a reference through
`POST /v1/products/{product}/environments/{environment}/odoo-secret-references/reconcile`
with `create_missing: true`. That mode can add a missing parameter only on a
testing lane, using its already declared, independently supplied, exact-lane
runtime binding. Default and active-policy integration markers determine which
allowances are required. Runtime key-safety policy still applies. Existing
literals are not replaced, and distinct parameters cannot share a lossy neutral
transport name. The normal `create_missing: false` correction remains available
for existing references, including production.

Production can also add a missing parameter while its product has no live
release. The authority is the product profile's current record:
`production_use: prelaunch`, set through the explicit write path. Its binding must be the exact production lane's
declared, supplied `prod_only` credential. A value typed into the production
lane's own `ODOO_OVERRIDE_SECRET__CONFIG_PARAM__*` field is declared `prod_only`
automatically, so saving the key there meets this when product setup declares
that field for exactly this lane. Other production secrets keep their copy rules.
Testing allowances do not apply, and
the runtime key-safety policy is checked for production. Once the product is
recorded as live, or while its use is unknown, production refuses with
`testing_lane_required`.

Reference creation has a names-only dry-run, exact lane confirmation, reviewed
digest, atomic authority checks and metadata readback. A first override record
is created only while it remains absent. Apply requires an `Idempotency-Key`;
the reference and its completion receipt commit together. After a lost response,
the browser retains the metadata request and retries that original key, including
after reload. A replay proves the earlier operation completed; **Read stored Odoo
references** obtains current metadata separately. Neither operation reads a secret
version. Existing URL-writer and literal behavior is unchanged.
Adding a reference preserves the override record's existing apply schedule and
unrelated intent. A newly created record uses the normal deploy/promotion schedule.

Secret storage, reference metadata, provider runtime sync and Odoo post-deploy
are separate outcomes. After supported sync and post-deploy, the existing
testing-lane database integration readback queries the typed payload's secret
parameter names. Production readback keeps its existing protected-store-key scope.
PostgreSQL compares nonempty values itself and returns names only. Evidence
includes `odoo_config_parameter_present` and, on failure,
`odoo_config_parameter_missing`; the post-deploy result prefixes these with
`post_deploy_readback_`. Missing and whitespace-only values fail the readback.
This confirms nonempty database presence, not equality to the supplied key; a
secret record or provider environment entry alone is insufficient. Legacy names
that cannot safely appear in a marker retain their earlier readback behavior;
new reference creation accepts only safe names. No values or secret hashes
are emitted.

For an existing read-only import source, the same reference route accepts
`create_missing: true` with `allowance_kind: "read_only_source"`. It selects only
the already configured exact-testing-lane binding and requires a recorded
`read_only_source` allowance with grant evidence for each recognized integration.
Keys with no recognized integration are refused. Shared-safe bindings additionally
need their own read-only sharing reason and evidence. Active key-safety rules,
exact review, atomic metadata checks,
idempotency and readback still apply. This records a pointer without reading,
copying, reclassifying or creating a credential. It neither installs an importer
nor syncs runtime settings, probes privileges or starts an import. Actual
delivered/applied agreement, verified TLS and runtime-origin grants must qualify
before import execution. The default private-integration path still requires an
independently supplied testing credential and a `dev_store` allowance.

A typed config-parameter's `secret_binding_id` identifies the binding delivered
under its neutral `ODOO_OVERRIDE_SECRET__CONFIG_PARAM__*` environment key. The
payload keeps both fields for adapter compatibility. The adapter consumes the
environment key; Launchplane checks the binding metadata before rendering. A
context binding shadowed by an exact-lane binding must be reconciled before
replacement planning, runtime delivery or post-deploy can render that override.
An explicitly selected Fishbowl preview source is separate: its existing copy
resolver qualifies the read-only testing binding and delivers that binding's
value directly. Its transient payload must match that exact qualified source
and preview; it cannot waive agreement for a stored lane override.

When a lane's references disagree, its replacement plan is blocked with
`config_parameter_secret_reference_disagrees`, and the plan's blocker keys, the
failed deploy's `error_detail_keys` and `path-check` name the affected
`ODOO_OVERRIDE_SECRET__CONFIG_PARAM__*` keys. A reference that cannot resolve
at all keeps `compose_or_override_render_failed`, with the same key names.

From a terminal, run the correction through the installed Launchplane admin helper:

```bash
uv run python scripts/reconcile-odoo-secret-references.py read \
  --operator-helper <installed-launchplane-skill>/scripts/launchplane-write-action.py \
  --product <product> --environment <environment>
uv run python scripts/reconcile-odoo-secret-references.py dry-run <same arguments> \
  --evidence-file <new-private-review-file>
uv run python scripts/reconcile-odoo-secret-references.py apply <same arguments> \
  --evidence-file <same-review-file> --reviewed-dry-run
```

Dry-run saves the value-free review outside the repository. Apply sends that
review's keys and digest with the lane confirmation, then reads the plan again
and passes only when the readback is nonempty, contains exactly the reviewed
key set and every entry is `already_agrees`. Empty, missing or extra keys leave
the correction `accepted_unverified`; preserve its trace and inspect the lane
before considering another apply.

Use the service route
`/v1/products/{product}/environments/{environment}/odoo-secret-references/reconcile`:

1. GET the value-free plan, or POST `{"mode":"dry-run","keys":["example.password"]}`
   to select existing secret-backed parameters. The result lists parameter/key
   names, whether each reference agrees, and a `review_digest`. It reads secret
   metadata only, never secret versions, ciphertext or passwords.
   GET reviews all secret-backed parameters and returns an empty plan when none
   exist. To review a subset, POST that subset in dry-run mode; apply must use
   exactly the reviewed key set, or the digest will differ.
2. After reviewing the exact lane and plan, POST the same `keys`, `mode: "apply"`,
   the returned `review_digest`, and `confirmation: "APPLY PRODUCT/ENVIRONMENT"`.
   Use the existing signed-in admin or `local_operator` service authentication;
   browser writes require Origin and CSRF. GET requires
   `product_environment.read`, dry-run requires `product_config.plan`, and apply
   requires `product_config.apply` for that product/lane. Terminal-agent
   credentials remain read/plan only. This adds no authorization grant.
3. Apply changes those reference pointers to the bindings already selected
   by lane delivery. Its independent record readback must match. GET again to
   confirm `already_agrees`. No managed secret, binding, classification, sharing
   metadata, runtime environment, provider or Odoo database is changed. Full
   override intent and apply receipts are preserved. `updated_at` and
   `source_label` record the metadata edit's time and service path; keep its
   authenticated request/trace receipt with the reviewed production operation.

The review covers the product profile, full override snapshot, lane secret
metadata (including versions and disabled candidates) and retirement metadata.
The service replans on apply and checks those snapshots under the authority
transaction lock, including newly inserted candidates. HTTP 409 means read the
record back and review again; the correction may have committed before a
subsequent edit changed its readback. Never replay an uncertain write blindly.
Changing a literal's JSON type also invalidates the snapshot; unrelated values
retain their types when an override is written.
An already-agreeing plan with a fresh digest applies as a no-op. An old digest
does not authorize another correction after the record changes.

Missing, disabled, wrong-scope, wrong-key or ambiguous references fail closed.
Context inheritance follows normal lane delivery; global and other-product
secrets cannot be selected. The correction cannot create/relabel/copy a secret
or unretire a key. Resolve those separate authority problems through their
existing supported paths, then obtain a fresh plan. After later selection drift,
use this same reviewed correction again; do not remove the render check.
There is no automatic inverse to an obsolete pointer: recovery always follows
current delivery authority. Reverting source does not undo corrected metadata,
whose payload schema remains compatible.

Deploy compatible API/worker source before using the route. Source delivery is
not permission for a production correction or a later sync/deploy. Each live
action retains its own review, authorization and Director/Client boundary.
Enforcement becomes active with this source. A lane with a known mismatch
remains blocked until its separately authorized reviewed metadata correction;
do not attempt a release or post-deploy on that lane first.

## Current Contract

[Testing local credentials](testing-local-credentials.md) are generated and
encrypted inside Launchplane, with a supported dry-run/apply/readback path and
an all-product overlap audit. Production bindings remain unchanged.

[Private testing TLS](private-testing-transport.md) uses purpose-separated
Chris-owned certificate/key files, mounted read-only by the isolated proxy.
Agents handle only public CA/leaf metadata and custody references. The optional
testing endpoint `tls_ca_pem` stores public CA certificates with that exact
endpoint; its probe uses a separate verified TLS context trusting only that public bundle. It is not a managed
secret, private-key input or process-wide trust change. The receiver's CA bundle
and real issuer/key provisioning remain the custodian's reviewed steps.

The [testing local-consumer path](testing-local-consumer.md) delivers one exact
testing bridge binding through a reviewed recipient-encrypted envelope issued by
an administrator or an agent with existing exact-testing-lane authority.
It exposes no plaintext read and creates no client service credential or grant.
The local receiver verifies current custody and actual testing-server
authentication before creating a separate private token file.

- Dokploy credentials belong to `launchplane`.
- Launchplane can now persist managed secret values in the Postgres
  shared-service backend when `LAUNCHPLANE_DATABASE_URL` is configured.
  Secret versions are encrypted before Launchplane stores them.
- New deployments must use `LAUNCHPLANE_SECRET_KEYS_JSON` with explicit, canonical
  high-entropy Fernet roots to manage encryption keys. Generate roots with a
  cryptographically secure secret manager or `Fernet.generate_key()` and store
  the JSON value in the Launchplane service bootstrap secret, never in the repo.
  Existing deployments can temporarily keep `LAUNCHPLANE_MASTER_ENCRYPTION_KEY`
  as a migration-only historical root.
- Keep bootstrap values only in process env long enough to write the real
  Launchplane-managed secret records.
- Runtime environment truth should live in Launchplane DB records in steady
  state.
- Live Dokploy `target_id` values belong in Launchplane DB-backed target-id
  records.
- Optional ship-mode overrides such as `DOKPLOY_SHIP_MODE` now belong in
  runtime-environment records instead of the service host env surface.
- Launchplane preview routing now uses a dedicated `LAUNCHPLANE_PREVIEW_BASE_URL`
  runtime-environment value instead of piggybacking on ordinary live-instance
  web base URLs.
- Product backup, rollback, maintenance, and preview drivers should resolve
  runtime worker commands, host/user metadata, and non-secret operation settings
  from DB-backed runtime-environment records. Private keys, tokens, and
  known-host material must come from managed secret bindings.
- Runner-host hygiene cross-repository evidence uses a dedicated GitHub App.
  Store its non-secret client ID in the documented repository variable and its
  private key in `LAUNCHPLANE_RUNNER_HOST_HYGIENE_GITHUB_APP_PRIVATE_KEY`.
  The workflow passes the private key only to the commit-pinned official token
  action, requests read-only Actions and Administration permissions for the
  runtime-derived repository set, and uses the resulting installation token
  only in the executor step. The token is revoked at job completion and is not
  persisted in artifacts, audit records, logs, or Launchplane managed secrets.
  Do not retain a PAT fallback.
- Existing caller-rule maintenance in `Generic Web Preview Authorization` uses
  a dedicated read-only GitHub App to resolve immutable repository and
  repository-owner ids before protected review. New-product native onboarding
  uses the configured source-host helper described in
  [operations](operations.md#native-target-allocation). Store its
  client id in `LAUNCHPLANE_ONBOARDING_GITHUB_APP_CLIENT_ID` and its private key
  in `LAUNCHPLANE_ONBOARDING_GITHUB_APP_PRIVATE_KEY`. Install it only on product
  repositories that admins may onboard and grant only repository Contents
  read plus the GitHub App's mandatory metadata read access. Contents read is
  the minimum permission that lets an installation be scoped to selected
  private repositories; the workflow requests that exact permission when it
  mints each repository-scoped token.
  The workflow passes the key only to the commit-pinned official token action,
  uses the short-lived token only for repository metadata lookup, and does not
  persist the token or private key in plan/apply artifacts. Do not use a PAT or
  the Launchplane service GitHub App as a fallback. Do not wait for a failed
  authorization run to discover a missing installation.
  Before dispatch, admins should verify this selected-repository installation
  instead of waiting for repository metadata token minting to fail.
- Advisory engineering and Client check-run projection uses its own dedicated
  GitHub App. Store its numeric id as the DB-backed Launchplane service-context
  runtime value `LAUNCHPLANE_ADVISORY_GITHUB_APP_ID` and its private key as the
  managed-secret value `LAUNCHPLANE_ADVISORY_GITHUB_APP_PRIVATE_KEY`. Install
  it only on repositories that receive advisory governance checks and grant
  only Checks write plus mandatory Metadata read. Launchplane mints a
  repository-scoped installation token, verifies exact App, installation,
  repository, and permission identity, revokes the token after use, and never
  persists or logs the token.
  Do not reuse onboarding, runner-host-hygiene, PAT, or ordinary service tokens.

## DB-Backed Secret Resolution

- Launchplane reads DB-backed managed secrets first when matching secret records
  exist for:
  - Dokploy `DOKPLOY_HOST`
  - Dokploy `DOKPLOY_TOKEN`
  - runtime-environment keys that look like secrets, such as `*_PASSWORD`,
    `*_TOKEN`, `*_SECRET`, and `*_KEY`
- Runtime environment records do not fall back to repo or XDG files.
- Dokploy credentials do not fall back to repo files, XDG files, or process
  env. Missing managed bindings are a hard error.
- Secret status surfaces return metadata only. Launchplane does not expose
  routine plaintext read commands or service endpoints.
  `GET /v1/secrets/{secret_id}` and context/instance secret inventories expose
  `current_version_value_origin` from the exact current immutable version,
  without decryption. A null value means origin is unknown or the current
  version is missing; a missing version also has an empty current-version
  timestamp. Neither mutable binding metadata nor another version certifies
  origin. This diagnostic does not qualify external-resource isolation or change
  observer/deploy gates.
- Credentials that only Launchplane's own jobs use for one lane, such as the
  production backup and VeriReel Proxmox SSH keys, live in the
  `launchplane_worker` integration, stored for exactly that lane. They are not
  part of the lane's runtime environment, so no deploy or sync can deliver them
  to an app. Store new worker credentials there with `context_instance` scope.
- Launchplane's own service credentials live in the `launchplane_service`
  integration; no app environment resolves it. GitHub credential selection and
  obsolete service-token retirement follow the single
  [GitHub delivery identity contract](operations.md#github-delivery-identity).
- The GitHub App webhook secret that verifies `POST /v1/github/app-webhook`
  deliveries lives in the `github_app_webhook` integration, context
  `launchplane`, binding key `webhook_secret`: exactly one configured,
  context-scoped, write-only binding. It is resolved per request and used for
  nothing else. When it is missing the route returns `503` and records nothing.

## Managed Secret Model

Managed secrets are the durable value boundary for secret-shaped runtime and
provider inputs. A secret record names the stable Launchplane secret identity;
secret versions hold encrypted value payloads and rotation metadata; bindings map
runtime-facing keys to the current allowed secret version for a product context
or Launchplane-owned integration.

`secret_id`, `version_id`, and `encryption_key_id` are identifiers, not secret
material. They must be stable, opaque, unique within their record family, and
safe to show in redacted audit or admin status surfaces. They must not encode
real plaintext values, provider tokens, admin identities, tenant values,
domains, or topology. `current_version_id` points to the active secret-value
version; it is not the encryption-key id and must not be overloaded as rotation
state for the master encryption root.

New writes create a new version and move the current-version pointer only after
the encrypted payload, metadata, binding checks, and audit record are durable.
Old versions remain evidence until an explicit retirement or retention policy
marks them unusable. Missing, disabled, ambiguous, or unlabeled versions fail
closed rather than falling back to process env, local files, previous ciphertext,
or provider-side env dumps.

## Encryption Key IDs And Rotation

Every encrypted managed-secret version should record the non-secret
`encryption_key_id` that identifies which Launchplane decryption root encrypted
that version. The active key id is used for new writes. Allowed historical key
ids may decrypt old versions only during an explicit rotation or recovery window.

Use the `managed-secret-reencryption` privileged operation through the
[human plan, approval, and worker flow](privileged-operations.md#approval-and-execution-boundary).
See [re-encryption planning evidence](#re-encryption-planning-evidence) for its
redacted result and the [legacy route boundary](privileged-operations.md#legacy-re-encryption-route).
Keep historical roots available until fresh planning evidence proves they are
ready for retirement.

`LAUNCHPLANE_SECRET_KEYS_JSON` has this bootstrap-only shape:

```json
{
  "active_key_id": "root-2026-07",
  "keys": {
    "root-2026-07": "<canonical-url-safe-base64-fernet-key>",
    "root-2026-04": "<historical-canonical-url-safe-base64-fernet-key>"
  }
}
```

Key ids use 1-64 ASCII letters, digits, dots, underscores, or hyphens. Each key
must be the exact URL-safe base64 encoding of 32 high-entropy bytes. Launchplane
rejects passphrases, whitespace-normalized values, low-diversity test material,
unknown JSON fields, missing active keys, and mismatches between the JSON legacy
entry and the legacy bootstrap variable.

### Migrating The Legacy Root

Existing secret-version payloads without an explicit historical label resolve
to the compatibility id `launchplane-master-key`. To migrate without deriving or
printing the old root:

1. Keep the existing `LAUNCHPLANE_MASTER_ENCRYPTION_KEY` set on the deployed
   Launchplane service.
2. Add `LAUNCHPLANE_SECRET_KEYS_JSON` with a new canonical active key. Do not
   copy a legacy passphrase into the JSON map. Launchplane loads the legacy env
   value as the historical `launchplane-master-key` only for this migration
   window.
3. Run dry-run and stop if any version is unreadable or the reported plan does
   not include the expected legacy-key usage.
4. Apply with the matching digest and verify the next dry-run reports
   `launchplane-master-key` as ready for retirement.
5. Remove `LAUNCHPLANE_MASTER_ENCRYPTION_KEY` and restart the service. A final
   dry-run must remain clean before the old bootstrap secret is destroyed.

Launchplane self-deploy must carry `LAUNCHPLANE_SECRET_KEYS_JSON` through its
reviewed bootstrap-secret path and validate the resulting target environment
before provider mutation. It may remove the migration-only legacy root only
when the remaining canonical configuration is valid; malformed, mismatched, or
rootless target state fails closed before deployment.

The `Deploy Launchplane` workflow accepts the canonical key ring only from the
repository secret `LAUNCHPLANE_SECRET_KEYS_JSON`. Manual dispatch chooses an
explicit `bootstrap_secret_operation` of `preserve`, `install`, or `remove`.
Automatic deployments always preserve the target value; a missing repository
secret never removes the active key ring. `install` requires non-empty JSON,
minifies it before the private self-deploy request is written, and may use an
admin-reviewed `self_deploy_idempotency_key`. `remove` is an explicit
rollback or retirement action and never follows merely from secret absence.
Both operations use exact target-state preconditions. A post-mutation workflow
failure automatically attempts the inverse key-ring change against the same
immutable image, guarded by the reviewed value and a unique forward deployment
marker; a distinct rollback marker proves restart completion. Ambiguous or
stale state fails closed for manual admin follow-up instead of applying a
blind inverse. The workflow removes private self-deploy payload files at job
completion and must not copy the key-ring value into outputs, summaries,
artifacts, or logs.

Old ciphertext versions and audit metadata retain the old/new key ids and
version ids as rollback evidence. To roll back before destroying an old root,
restore that root as an allowed active key and run the same audited dry-run/apply
flow in reverse; Launchplane creates new versions instead of mutating history.

Rotation is a service/storage operation, not a product workflow shortcut. It
must not copy plaintext into GitHub issues, workflow logs, checked-in files,
admin-local env files, provider env dumps, or docs. Ambiguous key ids,
missing key ids, missing decryption roots, or mismatched active/historical key
state block the read or write instead of silently trying another source.

## Secret Provider Boundary

The accepted provider is Launchplane-managed secrets backed by Launchplane
storage and a minimal bootstrap decryption root. Future Vault, HSM, KMS, or
cloud-secret-manager integrations are deferred provider candidates. They require
a named Launchplane problem, local/dev bootstrap plan, the party that operates it,
failure mode, rollback posture, and proof that live secret values and assignments
remain out of checked-in files.

Provider adapters expose generic operations only: write encrypted version,
resolve metadata, resolve plaintext for an authorized in-process use,
re-encrypt/rotate, disable/retire, and append audit evidence. Drivers, workers,
and product-specific code request resolved secret bundles from Launchplane; they
must not query secret tables, inspect ciphertext, choose encryption keys, or
carry provider credentials as their own authority. Provider adapters do not own
product, lane, topology, authz, or runtime configuration authority.

## Plaintext Exposure And Audit

Plaintext exists only at the last responsible moment for an authorized
service-side use, such as rendering a provider request body, preparing a worker
environment, or applying a runtime payload after authorization and runtime
key-safety checks pass. Routine service, CLI, workflow, UI, and agent responses
return metadata only.

The product/environment managed-secret form keeps plaintext only in uncontrolled
password inputs and the immediate request local variable. It clears every value
before dispatch and again on secret-input validation failure, HTTP failure,
route change, and unmount. A successful dry-run retains only redacted plan
evidence, the operation fingerprint/idempotency identity, and trace metadata;
the admin must re-enter the same values for apply. Persisted product-config
continuity and idempotency fingerprints that cover secret input use a
server-keyed, purpose-separated HMAC derived from the active managed-secret
root, never an unkeyed secret verifier. Secret values must not enter React state,
URLs, browser storage, operation receipts, rendered errors, console or telemetry
events, fixtures, or live-target next-action evidence.

Product-config dry-run does not decrypt an existing secret to compare equality.
Submitting a binding that already exists plans and applies a new encrypted
version as an explicit rotation. This keeps dry-run free of plaintext resolution
and avoids retaining or auditing a value comparison solely to report
`unchanged`.

Any plaintext resolution or reveal attempt must append redacted audit evidence.
Audit payloads may include actor or subject type, reason, trace id, operation or
intent id, binding id, secret id, version id, encryption key id, destination
class, and finding codes. They must not include plaintext, ciphertext, token
prefixes, provider env dumps, request bodies that contain secrets, or values
derived from secret material.

Trusted admin reveal paths, if added later, must be deliberate, reasoned,
scoped, audited, and separate from routine metadata reads. Missing authorization,
missing runtime key-safety approval, missing secret version metadata, or missing
decryption key state denies the reveal or resolution.

## Runtime Key-Safety Gates

- Runtime key-safety gates classify managed secret bindings by binding key and
  Launchplane metadata, not by plaintext value. The initial classification
  contract is `prod_only`, `testing`, `preview`, `non_prod`, and `shared_safe`.
- The active DB policy record is the only source of key-safety rules. Deploys
  do not import rules. Admins change a rule through
  `POST /v1/runtime-key-safety/policies/apply`, or declare a lane secret's class
  in product-config; secret values still go through product-config managed
  secret writes.
- Shared and production runtime mutations must execute through the deployed
  Launchplane service API or a Launchplane UI path backed by that API. Do not use
  local CLI live-target mutation commands from arbitrary checkouts as a fallback
  when the service API is missing; add the service boundary first so the
  deployed runtime resolves DB-backed target authority and records sanitized
  audit evidence.
- Live target runtime sync uses `POST /v1/live-target-runtime/apply` or the
  `live-target-runtime.yml` workflow wrapper. Dry-run and apply both return
  sanitized key/count evidence.
- Live target runtime sync and Odoo target replacement deliver the site's own
  environment for the lane:
  the site's context and lane settings, the tracked target's settings, secrets
  stored for exactly that lane, and, for testing and prod lanes only, secrets
  shared across the site. Global settings and secrets, other sites' values, and
  worker credentials (the `launchplane_worker` store) are never delivered.
  Previews and lanes with unrecognized names get only secrets stored for them.
  No declaration is needed to deliver a key; a managed secret the product
  profile does declare must be present, or the sync is refused.
- Odoo stable lanes declare their compose runtime contract in product onboarding
  seed material: `ODOO_DB_NAME`, `ODOO_DB_USER`, `ODOO_DATA_VOLUME`,
  `ODOO_LOG_VOLUME`, `ODOO_DB_VOLUME`, and managed secret bindings for
  `ODOO_ADMIN_PASSWORD`, `ODOO_DB_PASSWORD`, and `ODOO_MASTER_PASSWORD`. CM prod
  uses DB `cm` with `cm_prod_odoo_*` volumes; OPW prod uses DB `opw_prod` with
  `opw_prod_odoo_*` volumes.
- Gates fail closed when a required binding is missing, disabled, ambiguous,
  unclassified, or scoped outside the target context/instance. A target with an
  unknown environment class also fails closed.
- A binding stored for exactly the target's context and instance resolves for
  no other lane, so on a `prod`, `testing`, or `dev` target the lane is its
  classification and it needs no policy rule. An explicit rule for the key
  still applies unless the exact binding independently declares a non-production
  class as described below. Preview targets never get this: previews copy
  template-lane values, and their check retargets the template's bindings to
  the preview, so a copied lane secret still needs an explicit rule. An Odoo
  preview receives a copied integration credential without such a rule as an
  empty value and its plan lists the key name instead of refusing to start.
- The writer of a secret stored for one exact lane can declare its class with
  `secret_class` on a product-config secret entry (scope `context_instance`
  only). Launchplane stores it on the binding as `declared_secret_class`, and
  key safety refuses it when the class is not allowed for the lane, for example
  `prod_only` on a `testing` lane. A declaration covers that binding only; a
  later write without `secret_class` clears it. A valid explicit `testing` or
  `non_prod` declaration for an exact testing runtime binding whose value was
  independently supplied or service-generated takes precedence over a key-name rule: the credential is independent of production's
  credential with the same name. On a production lane, only a `prod_only`
  binding that [qualified first-empty generation](#first-empty-odoo-runtime-credentials)
  wrote for exactly that lane takes the same precedence; supplied, copied and
  provider-adopted production values keep their key-name rule. This does not apply to shared bindings,
  `shared_safe` declarations, dev targets or previews. Their policy rules
  remain in force. An explicit class incompatible with the stable lane is refused.
  Integration-marker keys never use this precedence exception, including markers
  added by the active policy.
- Product-config records the binding's `value_source` as `supplied`, `copy`,
  `provider` or `generated`, based on the actual value input. Callers cannot assert that origin
  through classification metadata. A new value reaches every binding of its
  secret, so product-config and the plain `secrets put` writer refuse a value
  under one binding key (`secret_origin_alias_refused`) while another binding
  key of that secret records a different origin; the plain writer records none,
  so it refuses beside any recorded origin. Entries in one product-config
  request that name the same secret count as each other's bindings. Write the
  value through that binding key, or give the new binding its own secret name.
  A `runtime_environment` value also commits only if that secret's bindings are
  unchanged since planning; otherwise nothing is written. Product-config routes
  answer `matching_dry_run_required` (`secret_copy_source_changed` when the
  request copies); review a fresh dry-run, which shows the current bindings.
  The plain writer asks you to retry. Values for other integrations, whose
  origins key safety does not read, are written without that check. Copied, provider-adopted and older bindings
  without origin metadata keep key-name policy precedence during planning and
  subsequent delivery; merely declaring them `testing` cannot override that rule.
- The environment managed-secret form stores independently supplied runtime
  values for a testing lane with inferred class `testing` only for ordinary keys.
  An admin can explicitly choose `testing` for an independently qualified
  integration key; the form carries that declaration to the existing runtime
  key-safety evaluator without overriding policy rules. It accepts neither cross-lane
  references nor shared binding destinations. Production entry and the separate
  reference-copy path keep their existing rules; a production-only source cannot
  become a testing credential by copying or relabelling its destination.
- Managed-secret form availability checks that an active policy exists, rather
  than evaluating invented bindings for values that have not been entered.
  Missing values remain `missing` in config status, and do not disable first
  entry. An absent policy disables entry; dry-run and apply evaluate the actual
  proposed bindings and refuse incompatible classification or missing bindings.
- A production integration credential never takes its classification from a
  `testing` or `dev` lane, because the lane cannot tell a production key from a
  test key. A binding whose key names an integration needs a policy rule or a
  declared `secret_class` there, even when it is stored for exactly that lane.
  Code recognizes integrations whose keys can change a live business system;
  `DEFAULT_INTEGRATION_KEY_MARKERS` in `control_plane/runtime_key_safety.py`
  owns the defaults, matched on whole underscore-separated key parts.
  Display-only map and media keys use ordinary lane classification and are not
  omitted from Odoo previews by the default integration guard. Explicit policy
  rules and product-specific markers still apply.
  The active policy record's `integration_key_markers` add
  product-specific ones. Policy apply adds markers and never removes one. `prod`
  lanes keep the lane-exact shortcut.
- A production integration key may sit on a `testing` or `dev` lane only for a
  reason on an allowlist, recorded with evidence. Declaring such a key
  `shared_safe` on a non-production lane also needs a `sharing_reason` on the
  product-config secret entry: `kind` (`read_only_source`, `dev_store`,
  `pre_live` or `site_shared`, the lane integration allowance kinds plus
  site-shared keys), `reason`, and `evidence` saying who verified the key, when,
  and what they saw. `pre_live` is for `testing` and `dev` lanes only.
  Launchplane stores it on the binding with who recorded it and when, and a
  later write of the key needs it again. A product-config write that declares
  `shared_safe` on an integration key without one is refused
  (`sharing_reason_missing`), and so are deploy-time checks, readiness and the
  read-back for a key already bound without one. A key declared `testing` or
  `non_prod` is a non-production key and needs none.
- Nothing in Launchplane checks what a token can actually do. `read_only_source`
  is a person's statement that they verified the token's permissions in the
  provider and recorded it as evidence; Launchplane records it and shows it.
- The reason is metadata, never part of the value. The lane's integration
  allowances read (`GET /v1/product-config/integration-allowances`) lists the
  integration keys stored for that lane with their declared class and reason,
  and the product environment read shows both on each managed secret.
- Generic-web deploys, promotions and rollbacks read the lane's integration keys
  back after the deploy: the runtime key-safety rules run over every managed
  secret delivered to the lane whose key names an integration, and the result
  is stored on the deployment record as `integration_key_readback` (`pass`,
  `fail`, `unavailable` or `skipped`, with key names and finding codes only;
  records written before the sharing-reason transition ended may say
  `reported`). It records and does not refuse, because the deploy has already
  happened and a refused promotion would roll a live site back. Odoo lanes
  read their integration settings back from the database instead
  (`control_plane/integration_readback.py`).
- A non-production generic-web deploy (testing, or any lane whose instance is
  not `prod`) runs the same evaluation before the provider deploy and refuses
  on `fail`, naming the binding keys and finding codes. It also refuses when
  the lane receives managed runtime keys but no active key-safety policy is
  readable. An in-place refusal is recorded as a failed deployment with no
  provider effect; a cutover refusal raises before creating a deployment record.
  Testing rollbacks also run this check, so unsafe keys must be corrected before
  retrying a held testing cutover. Production deploys, promotions and production
  rollbacks keep only the recorded read-back. Previews deploy through their own
  path, which checks the keys a preview copies from its template lane before
  creating the preview.
- `prod_only` bindings are allowed only for `prod` runtime targets. `testing`
  targets may use `testing`, `non_prod`, or `shared_safe` bindings. `preview`
  targets may use `preview`, `non_prod`, or `shared_safe` bindings.
- Gate output may include binding keys, binding ids, secret ids,
  classifications, and finding codes. It must not include secret plaintext,
  ciphertext, provider env dumps, or token prefixes.
- Runtime key-safety policy records live in
  `launchplane_runtime_key_safety_policies`. Admins import JSON policy
  records with `launchplane runtime-key-safety import-policy`, inspect active
  records with `launchplane runtime-key-safety list-policies`, and run a
  metadata-only check with `launchplane runtime-key-safety evaluate` before a
  workflow mutates runtime keys.
- `POST /v1/runtime-key-safety/policies/apply` is DB-backed, additive by
  binding key, and carries only binding metadata such as class, context, and
  instance scope. It must not carry secret plaintext or provider env dumps.
- Evaluation reads only Launchplane managed secret bindings for the requested
  context and instance. If no active policy record exists, the gate fails closed
  instead of falling back to service-host env or product-local scripts.
- Policy rules can allow dynamic preview instances with paired `allowed_targets`
  entries that combine an exact preview context with `instance_patterns`, for
  example `pr-*`. Use paired patterns for reusable preview lanes instead of
  adding one-off PR instance names to policy records or broadening stable scope.
- VeriReel previews copy the testing template's settings but never its secrets.
  The driver generates each preview's own `DATABASE_URL` (its own database
  role and password), `BETTER_AUTH_SECRET`, `VERIREEL_SECRETS_MASTER_KEY`,
  `VERIREEL_CRON_SECRET`, and `VERIREEL_SMOKE_MAINTENANCE_SECRET`, and drops
  every other template key that looks like a credential: a name containing
  `PASSWORD`, `PASSWD`, `TOKEN`, `SECRET`, `KEY`, or `CREDENTIAL`, or a URL value
  with an embedded password. `NEXT_PUBLIC_*` keys are browser-bundled and kept.
  Previews run unmerged code, so no key-safety policy is consulted.
- Delegated backup and rollback workers read their SSH credentials from the
  `launchplane_worker` store for exactly their lane. That store is never part of
  an app's environment, so no policy gate is needed before the worker starts.
- Product-specific workflows that sync resolved runtime environment values into
  live Dokploy targets, such as Odoo prod rollback target env updates, must
  evaluate managed runtime secret bindings before writing the live env payload.
- Product-specific artifact/build workflows that pass resolved runtime
  environment payloads to delegated tooling, such as Odoo artifact publish,
  must evaluate managed runtime secret bindings before starting that tooling.

## Bootstrap-Only Env

- Treat these as bootstrap/process concerns, not product runtime truth:
  - `LAUNCHPLANE_DATABASE_URL`
  - `LAUNCHPLANE_SECRET_KEYS_JSON`
  - `LAUNCHPLANE_MASTER_ENCRYPTION_KEY` (legacy fallback)
  - policy/bootstrap selectors such as `LAUNCHPLANE_POLICY_*`
  - service-ingress bearer secrets such as
    `LAUNCHPLANE_TERMINAL_AGENT_READ_TOKEN` and
    `LAUNCHPLANE_EVERY_CODE_WORKER_TOKEN`
  - server-owned engineering-review worker identity settings
    `LAUNCHPLANE_ENGINEERING_REVIEW_WORKER_RUNTIME_ID` and
    `LAUNCHPLANE_ENGINEERING_REVIEW_WORKER_HOST`; request bodies cannot
    override them
  - route-specific webhook ingress secrets such as
    `LAUNCHPLANE_MANAGER_PREVIEW_GITHUB_WEBHOOK_SECRET`
- Treat these as DB-backed Launchplane-owned data instead of live service-host
  env once the shared store is available:
  - `DOKPLOY_HOST`
  - `DOKPLOY_TOKEN`
  - `DOKPLOY_SHIP_MODE`
  - per-context/runtime values such as `LAUNCHPLANE_PREVIEW_BASE_URL`,
    `GITHUB_TOKEN`, `GITHUB_WEBHOOK_SECRET`, and tenant/product env keys
  - product rollback, backup-gate, and maintenance worker values, with private
    key/token material stored as managed secrets

## Rules

- Do not keep real secret files in the repo checkout.
- Never commit alternate secret files or rendered env artifacts.
- Do not rely on a repo-local `.env` for control-plane-owned secrets.
- Missing Dokploy credentials are a hard error, not a silent fallback.
- Missing `LAUNCHPLANE_SECRET_KEYS_JSON` (and its legacy fallback `LAUNCHPLANE_MASTER_ENCRYPTION_KEY`)
  is a hard error when Launchplane needs to read or write DB-backed managed secrets.
- The live Launchplane Dokploy target should expose bootstrap env such as
  `LAUNCHPLANE_DATABASE_URL` and `LAUNCHPLANE_SECRET_KEYS_JSON`, while
  Dokploy credentials and runtime/product values should resolve from
  Launchplane-managed records instead of target env.
- Use `uv run launchplane service inspect-dokploy-target ...` to verify that
  the live Launchplane target has the required secret-backed contract without
  printing plaintext secret values.

## Local Runtime Contract

- `uv run launchplane environments resolve --context <ctx> --instance
<instance> --json-output`
  emits the resolved runtime environment payload for a tenant environment with
  secret-shaped values redacted by default. Use `--include-secret-values` only
  from a trusted admin shell when plaintext resolved values are required.
- `uv run launchplane environments put --scope <scope> --set KEY=VALUE --allow-direct-db-mutation`
  is an explicit local/bootstrap repair path for non-secret runtime values in
  DB-backed runtime-environment records and redacts values from command output.
  Secret-shaped keys are rejected and should be written with `secrets put`.
  Routine shared and production config changes should use product-config
  dry-run/apply through the deployed service route or Launchplane UI instead of
  arbitrary local runtime-environment writes.
- `uv run launchplane secrets put ... --allow-direct-db-mutation` is the
  matching explicit local/bootstrap repair path for direct managed-secret
  writes. Routine shared and production secret changes should use product-config
  dry-run/apply through the deployed service route or Launchplane UI instead of
  arbitrary local secret writes.
- `uv run launchplane secrets reencrypt --allow-direct-db-mutation` is a
  bootstrap/recovery-only dry-run. A direct apply additionally requires
  `--expected-plan-digest`, `--reason`, and `--apply`. Routine shared and
  production root rotation must use the governed privileged-operation UI and
  supervised worker rather than an arbitrary checkout or legacy service route.
- `uv run launchplane product-config apply --input-file bundle.json --dry-run`
  previews an approved product runtime/secret bundle without printing plaintext
  values or writing records. `--apply --allow-direct-db-mutation` writes non-secret runtime keys and
  managed secret values through the same DB-backed authority bundle. Runtime
  records, encrypted secret versions, current secret pointers, bindings, audit
  events, and applicable idempotency evidence commit together or roll back
  together. Run this command only
  from a trusted Launchplane context with current `LAUNCHPLANE_DATABASE_URL` and,
  when secrets are present, `LAUNCHPLANE_SECRET_KEYS_JSON` (or the legacy
  `LAUNCHPLANE_MASTER_ENCRYPTION_KEY`). Dry-run and
  apply both reject invalid secret scopes or scope/context/instance mismatches
  before any managed secret write starts. Runtime-environment secret bundles
  also require an active runtime key-safety policy that allows each requested
  binding for the target runtime class.
- A context-shared runtime secret still needs a lane for key-safety evaluation:
  keep `scope: context` on the secret entry and set the request's top-level
  `context` and `instance` to an owned stable lane. The stored secret remains
  context-scoped. Omitting the safety lane returns HTTP 400 with
  `runtime_key_safety_target_required` and a trace ID, before any configuration
  write. Context-wide non-secret settings and secrets in other purpose stores
  do not need a runtime key-safety target.
- Trusted local agents that need to call the deployed service instead of a
  browser session should source `~/.config/launchplane/local-operator.env` and
  use `LAUNCHPLANE_LOCAL_OPERATOR_TOKEN` for routine Director-agent writes under
  the [standing permission](authorization-authority.md#standing-agent-read-plan-and-proven-projection-permission)
  and endpoint admission. Rare privileged
  Director-agent writes can use `LAUNCHPLANE_LOCAL_ADMIN_TOKEN` only when matching
  `local_admins` authz policy rules grant the action. Write requests sent with
  either token must include a reason. Product-config apply also requires a
  previously recorded matching dry-run. They must still send plaintext secret
  values only in the request body over the Launchplane service API. Do not copy
  those request bodies into logs, GitHub issues, PR bodies, or docs.
- Product onboarding may create disabled managed-secret binding placeholders for
  expected runtime secrets. Once product-config writes the configured managed
  secret for the same integration, binding key, context, and instance, Launchplane
  retires the disabled placeholder from active runtime-secret lookups. Later
  onboarding imports preserve the configured binding instead of recreating the
  disabled placeholder.
- `uv run launchplane environments unset --scope <scope> --key KEY --allow-direct-db-mutation`
  removes stale keys from DB-backed runtime-environment records without reading
  or printing plaintext values. Use it only for explicit local/bootstrap repair.
- `uv run launchplane environments relabel --scope <scope> --source-label ... --allow-direct-db-mutation`
  updates stale source metadata without changing runtime values. Use it only for
  explicit local/bootstrap repair.
- In steady state that payload comes from Launchplane DB-backed runtime
  environment records.
- Launchplane preview write/build helpers read `LAUNCHPLANE_PREVIEW_BASE_URL`
  from the shared plus context-scoped runtime environment contract, with shared
  values providing the default and context values allowed to override it.
- `odoo-devkit` may consume that contract when an admin points
  `ODOO_CONTROL_PLANE_ROOT` at a valid `launchplane` checkout.
- When `odoo-devkit` is configured to use the control-plane contract, legacy
  devkit-local `.env` / `platform/.env` / `platform/secrets.toml` files should
  be removed so environment authority stays single-source and fail-closed.

## Bootstrap

Bring up the service with bootstrap env such as `LAUNCHPLANE_DATABASE_URL` and
`LAUNCHPLANE_SECRET_KEYS_JSON`, then write the durable DB-backed secret
and runtime records through the normal Launchplane commands. Dokploy
credentials belong in Launchplane-managed secrets before Dokploy operations run.

## Re-Encryption Planning Evidence

The `managed-secret-reencryption` privileged-operation descriptor is the
routine human planning surface for root rotation. It calls the existing
re-encryption computation with `apply=False` and stores only bounded evidence:
digests, counts, key IDs required for human retirement review, compatibility
state, actor/source metadata, and lifecycle timestamps.

Managed-secret IDs, secret-version IDs, ciphertext, plaintext, and raw error
strings are neither persisted nor returned in the agent projection. The agent
projection also excludes key IDs and request/actor details.

## Copying a product's own managed runtime secret

`GET /v1/products/{product}/secret-bindings` returns the product's configured
runtime secret bindings: name, binding key, scope, context, instance, declared
class, sharing reason and current version ID. It reads no ciphertext or value,
excludes global and worker/service stores, and requires product-profile read
access. It returns only bindings covered by the caller's existing `secret.list`
access, or by its `product_environment.read` on that product and the binding's
lane (its whole context for a site-shared binding), so an empty result does not
prove absence outside that access. Binding metadata is a record like the rest of
a product environment, and reading is never a stop, so the Director's agents
read it through the same standing environment read across products
(cbusillo/repairshopr_api#103). Preview
configuration scopes are included; removed-lane bindings and contexts shared
ambiguously between products are excluded.

### Read coverage and binding selection

The existing product catalog (`GET /v1/product-profiles`) and binding response
include `coverage`: `population`, `source`, `authorization`, `status` and explicit
`exclusions`. Catalog coverage is for active products within the requested
`driver_id`; an empty driver filter includes all drivers. A product-scoped catalog
reports `scoped` even when its returned subset is empty. It never reveals hidden
product identities or counts.

Binding `coverage` describes the copy metadata population above. `complete`
means unbounded source enumeration and authorized records within that stated
population, not every effective secret or every historical lane. The coverage
proof includes every configuration target, including the managed preview scope;
stable-lane authority alone cannot certify complete copy metadata coverage.
The storage adapter's `collection_read_coverage` attests unbounded profile, secret-record and
binding enumeration; a limited, unsupported or unknown collection keeps that
limitation in the response. Adapters without the capability report `unknown`.
These are current read observations, not an atomic snapshot or runtime proof.

For names-only selection evidence on the same binding endpoint, request
`include_resolution=true`. `integration` defaults to `runtime_environment` and
can explicitly select another existing integration without discovering hidden
integration names. Repeated `scopes` parameters select `global`, `context` and/or
`context_instance`; omitting them selects all three. For example,
`?include_resolution=true&integration=launchplane_worker&scopes=context_instance`
asks the shared selector the same scope question as the exact-lane worker
resolver. `lane_binding_resolution` states these inputs and reports each stable
lane declared in the product profile, its selected binding metadata and coverage.
The managed preview configuration scope is explicitly excluded from this
selection population, even though copy metadata can include it. Selection reads
no versions or values.

Selection uses the existing secret resolver's precedence before authorization.
Each lane's qualification view returns selected rows only when authority covers
every requested scope; otherwise the whole selection is withheld with `scoped`
coverage. A hidden higher-precedence source cannot make a readable shadow appear
or disappear in that view. The ordinary copy `bindings` remain available under
their existing eligibility and authorization. A context-only reader may request
only `scopes=context` for a complete answer to that narrower question; that does
not claim coverage of instance or global delivery sources. Coverage
depends on authority over every requested scope, even when no binding exists,
so it cannot reveal whether a hidden source exists. Complete global coverage
needs the existing Director-agent standing or policy-named administrator authority;
an allow on the empty context alone cannot prove every global source readable.
Other selection scopes require that standing or explicit `secret.list` to prove
complete scope coverage. Environment metadata access still returns authorized
copy names, but selection stays `scoped` without that proof. Metadata enumeration
still uses the shared resolver even when selection rows are withheld. Hidden
context-ownership records cannot change the qualification projection or its
coverage through inherited product-read rules.
Existing copy eligibility and grants are unchanged.

All-scope selection is not a delivery claim: site delivery may exclude global
or context sources, and worker delivery selects exact-instance sources. Declare
the appropriate scopes when qualifying one of those paths. Historical and
undeclared lanes and other integrations remain outside the stated population;
runtime delivery, value validity and health need their own evidence.
The binding endpoint also accepts inactive products; active-fleet qualification
starts from the active catalog. `integration` and `scopes` affect only the opt-in
resolution view and do not filter or broaden copy `bindings` when that view is
not requested.

Consumers must preserve server coverage and requested selection evidence. Missing
coverage from an older server or projection is `unknown`; zero client omissions
does not prove server completeness. A bounded client projection must retain its
own bound separately and cannot turn partial rows into a complete inventory.

A product-config secret entry can use `copy_from` instead of `value`:

```json
{
  "binding_key": "INTEGRATION_TOKEN",
  "copy_from": {
    "context": "example-site",
    "instance": "prod",
    "version_id": "<version_id from the metadata read>"
  },
  "secret_class": "shared_safe",
  "sharing_reason": {
    "kind": "read_only_source",
    "reason": "Testing reads the same source",
    "evidence": "Client verified read-only permissions on <date>"
  },
  "description": "Read-only source verified by the Client"
}
```

The top-level product-config target is the destination lane. The source must be
a configuration scope of that same product, and the destination must be exact
in `runtime_environment`. The source binding key is the destination binding key;
renaming a token to bypass integration key safety is not supported. Neither a
source product nor another secret store can be supplied. Site-shared sources
may be selected when that source lane has no configured exact binding. Ambiguous,
disabled, missing or superseded sources are refused. Copies to the managed
`preview` scope use the same checks and must pass preview key-safety policy.
An explicit class on the source must allow the destination lane; a `prod_only`
source cannot be copied to testing by relabelling its destination `shared_safe`.

If a person verifies that such a source is shareable, a writer authorized for
the source lane can reclassify it without collecting its value: target that
same lane with `copy_from` pointing to its own current version, declare the
new class, reason and evidence, and dry-run/apply normally. This preserves the
value while writing a new encrypted version and its binding metadata. Reading
a source and writing testing do not authorize this production-lane write.

Every copy requires a declared class and an allowlisted sharing reason with
reason and evidence, in addition to normal runtime key safety. The caller needs
read access to the resolved source record's scope (whole context for a
site-shared source, exact instance for a lane source), either existing
`secret.read` or `product_environment.read` on the source's product, and
destination product-config access; the route creates no grant. The copy is
still a write, authorized by the destination's `product_config.apply`; naming a
source only needs the source to be readable, and its value never reaches the
caller. The resolved
scope is authorized before decryption. Launchplane does not verify token
permissions: a person verifies them and records who, when and what they checked.

Use the normal product-config dry run first, then apply the same reviewed
request with its idempotency key. The source version ID pins the review; a
rotation requires reading metadata and reviewing a fresh request. Dry runs
resolve metadata without decrypting. Apply decrypts inside the service and
writes a separately encrypted destination secret atomically, leaving the source
unchanged. Product ownership and source record/binding changes before commit
abort the copy. Both database-backed and filesystem bundles also abort if the
reviewed product profile changes before commit. The
audit records the source secret and version IDs.
Each immutable managed value version records its service-computed `value_origin`:
`supplied`, `provider`, `generated`, or unknown for historical values. Copies inherit
the exact reviewed source version's origin; re-encryption preserves it. Caller
metadata, binding names, relabels and onboarding updates cannot certify or change
value origin. The binding's method remains `copy`, so a copy earns neither fresh
local-generation credit nor the independently supplied key-safety exception.
The external-resource observer accepts only known supplied/provider versions.
Generated and unknown values, including copies, remain unavailable. A supported
product-config value write creates a new version with origin computed by the
service; historical origin is never inferred from mutable binding metadata.
Any required secret entry stays in that private value-writing flow, never comments
or agent evidence.
Provider adoption reads retained managed history after capturing the provider
environment. A matching value-backed key in the lane's current or declared
historical contexts leaves origin unknown, including disabled and retired
bindings: the provider may still hold an earlier generated value. Empty onboarding
placeholders without a secret record do not count as prior values. Other exact
lanes and unrelated contexts do not taint the lane. Adoption still works; a
product-config supplied-value write is the supported way to establish origin
when retained history prevents certifying the adopted value.
Completed retries replay before resolving or decrypting the source. Request,
response and audit metadata contain no secret value; subsequent live runtime
sync or deployment remains a separate operation.

## Adopting a provider-only credential

A lane's credential can live only in its provider env, for example a Dokploy
compose env set before Launchplane managed the lane. To store it as a managed
secret without anyone handling the value, use `adopt_from_provider` instead of
`value` (cbusillo/launchplane#2863):

```json
{
  "binding_key": "INTEGRATION_TOKEN",
  "adopt_from_provider": true,
  "secret_class": "shared_safe",
  "sharing_reason": {
    "kind": "read_only_source",
    "reason": "Read-only API access",
    "evidence": "Client verified read-only permissions on <date>"
  }
}
```

The service reads the lane's current provider env itself, takes the value of
the key named by `binding_key`, and stores it for that same lane. The entry must
be lane-exact in `runtime_environment` with a declared class; the sharing reason
follows the usual class rules. The value never appears in the request, response
or audit metadata; the audit event records `value_source: provider_env`.

Adoption only moves a value that lives on the provider alone. Dry run and apply
both refuse, with a fixed message and no value:

- `provider_secret_missing`: the key is absent or empty in the provider env.
- `provider_secret_already_recorded`: a Launchplane record already supplies the
  key for the lane (a runtime setting or a managed
  secret), or the destination secret already exists under another binding key,
  so adoption never replaces a recorded value.

Adoption only ever creates a secret. If the destination secret is recorded
between planning and commit, the commit stops with a 409
`provider_secret_already_recorded` and writes nothing; review a fresh dry run.
Apply needs a prior matching dry run, and reads the provider again, so a value
changed on the provider after the dry run is the one stored. Authorization is the
lane's `product_config.plan` and `product_config.apply`. Nothing is synced or
deployed: the provider copy stays in place and already holds the same value, and
a later live-target runtime sync delivers it from the managed secret. A
production secret adopted as `shared_safe` with a sharing reason can then be
copied to testing by reference, as described above.

## First-empty Odoo runtime credentials

For the first-empty production preparation contract in
[the service boundary](service-boundary.md#first-empty-odoo-production-inputs),
use `odoo_first_empty: "runtime_credentials"` on the existing config route.
Each `secrets` entry names an exact runtime purpose (`ODOO_DB_PASSWORD`,
`ODOO_MASTER_PASSWORD` or `ODOO_ADMIN_PASSWORD`), `generate: "odoo_first_empty"`
and `secret_class: "prod_only"`. The name equals its binding key, integration
is `runtime_environment`, scope is `context_instance`, and context/instance
must equal the original product's prod target. Omitted route fields use those
existing defaults. Never include `value`, `copy_from`, provider adoption or a
sharing reason. The `testing_local` request and testing namespace remain
restricted to testing.

A purpose with an existing binding or secret record cannot be rotated through
this intent. Other existing purposes and all non-secret settings are preserved.
A binding scoped to the lane or to its product context counts as existing. A
global binding the lane only inherits does not: the new exact-instance binding
takes precedence for this lane alone under normal delivery, and the global
record is not changed or read for its value. A global change between review and
apply still invalidates the review. Generation happens inside the service only
after current qualification and a matching reviewed apply; plans and completed
replays generate nothing. This uses the existing random generation, encryption,
binding, audit and atomic publication paths. No person account is created and no
credential is delivered to a runtime. Read names, IDs, version, scope and
provenance through the existing secret metadata and product-environment read
paths; values, ciphertext and value hashes are never review or response data.

A refused qualification keeps the same response for every cause. Its trace's
`handled_error_cause` service log names the source location of the check that
refused; a refused storage observation also carries the fixed program's line
numbers and hash. When both storage reads completed and differed,
`changed_sections` lists which of `volumes`, `containers`, `services`, `swarm`,
`selected`, `project_exists` and `docker_root` changed, by those fixed names
only, with `other` for any section without a fixed name. A refusal inside one
read has no `changed_sections`.

Use the supported [service-log reader](https://github.com/cbusillo/codex-skills/blob/main/skills/launchplane/references/service-log-reader.md)
and map the trace's location to the installed source revision. Each missing or
conflicting provider fact has a distinct site. Missing fields require a complete
provider observation, not an empty-state assumption. Identity failures need
target-binding qualification; populated environment, source or mounts need
existing-input ownership qualification before selecting an action. Enabled
auto-deploy needs the supported setup path to establish disabled state;
unverified auto-deploy needs observation-contract repair. If setup cannot meet
the prerequisite, route that concrete source gap without accepting a default.
The first refusal stops qualification; later checks remain unverified.

## Shared preview settings

See [preview runtime settings](preview-settings.md) for the managed `preview`
scope, precedence, UI and helper usage, and migration from profile overrides.
