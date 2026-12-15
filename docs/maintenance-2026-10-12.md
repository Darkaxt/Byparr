# Weekly maintenance, 2026-10-12

Authorization: already_authorized. The weekly maintenance instruction includes
review, integration, qualification, commit/push, deployment and transactional
cleanup. This record applies the existing POST, scripting, transactional admission,
queue feedback and Prowlarr compatibility specifications; it does not replace them.

## Scope and acceptance criteria

- M1: Review upstream `8bcc5e89c4e3378fb9559b2899b9d285fa1b69db` through
  `4e4e76ffed6aab08091c6f161e648a5dd0600dc7`. Integrate applicable fixes while
  preserving the fork contracts and other tasks' work. Record exclusions explicitly.
- M2: Verify changed behavior and existing POST/redirect/script/admission contracts
  using focused tests and the actual installed browser. A fresh original-endpoint
  Uptodown resolution/native original-APK check is required for this browser
  configuration change. Preserve a single browser during qualification.
- M3: Deploy the qualified image only to the existing Byparr service, preserving
  original endpoints/network/privacy, resource/security/storage/log settings and
  Prowlarr's pinned queue-aware image, identity and saved settings. Verify the
  original endpoint, real browser operation, health, queue and Prowlarr consumer.
- M4: Preserve the running qualified image/configuration during replacement and
  automatically restore them on qualification/deployment failure. Remove only
  reviewed task staging/test containers and unused superseded task images after
  success. Retain compact evidence and reproducible source; commit/push the
  completed result to origin/custom-post.

## Review decisions

The production runtime remains pinned to the existing immutable base, Invisible
Playwright 0.7.2 / invisible-core 20.15.0 / FastAPI 0.141.1 / trafilatura 2.2.0.
Production and repository worktrees were unchanged at preflight; the prior
verified Prowlarr client commit `703df0d` is local and will be included in delivery.

Applicable changes: `e65d809` (Uvicorn log level), `bfa03a4` plus `a5e903e`
(normal response cookies scoped to requested/final URL), `4e4340d` (disable
HTTPS-First navigation upgrade). Scripted response cookies continue to include
capture URLs, as required for native attachment handoff.

The settled-HTML fix in `c653b10` / `80dc9fc` is already implemented equivalently:
the fork reads HTML after its normal network-idle wait. Preserve scripted
navigation behavior and POST replay detection rather than replacing that logic.
Existing production tmpfs, shared memory and log bounds already satisfy the
disk-wear guidance; do not import upstream's misplaced build-only Compose fields.

Do not upgrade the qualified runtime implicitly. Upstream's vendored-error
imports and three-argument geolocation API require Invisible Playwright >=0.15;
live inspection confirms 0.7.2 exports neither Error nor TimeoutError, and its
prepare_session_geo takes two arguments. Those dependency/browser-dependent
changes are inapplicable to this pinned deployment. FastAPI/trafilatura/Ruff,
Ubuntu and lockfile updates are not deployed without a corresponding runtime
upgrade and qualification. Selective integration retains ancestry accurately;
the complete upstream main is reviewed, not recorded as fully merged.

## Stages and reconciliation

| Stage | Status | Criteria | Evidence |
| --- | --- | --- | --- |
| Compatible integration and qualification | COMPLETE | M1; M2 controlled fixtures | Reviewed selective integration; old-image regressions fail and candidate checks pass; installed cookie/GET/POST/redirect/replay/script/CSP/frame/cleanup fixtures and real HTTP FIFO/feedback/disconnect/overload checks pass with no OOM or PID-limit events |
| Production delivery and cleanup | COMPLETE | M2 original-endpoint Uptodown; M3-M4 | Live Uptodown/native APK and Prowlarr proxy pass; deployed service healthy; staging/test containers/superseded image removed; verified implementation 3ee93e4 committed and pushed to origin/custom-post |

Blockers: none after Tailscale SSH reauthentication. Tracked deferrals: none.
Runtime upgrades excluded above are review decisions, not claims of delivered
upstream dependency compatibility.

Recovery: keep the exact pre-cutover Compose bytes and current image ID for this
operation only. Stop production before starting a browser qualification instance.
On any failure, remove the qualification instance, restore the saved Compose
bytes and start only the original Byparr service, then verify readiness and a real
browser request. On success, remove the old image only after confirming it has
no container consumers, and remove the temporary Compose snapshot/staging.

## Verification and delivery evidence

The selected upstream changes are integrated with attribution in this record.
The only browser-launch conflict was resolved by retaining admission ownership
and cleanup around InvisiblePlaywright and adding the upstream HTTP preference.
No browser/dependency upgrade, Prowlarr rebuild, saved consumer edit or unrelated
service upgrade occurred.

Focused checks ran against the installed production dependency versions in a
disposable, limited container. Cookie-scoping and HTTP-preference regressions
fail against the previous production image and pass against the candidate.
POST/script/admission/offline navigation contracts pass. The existing updater
checks pass separately in their repository context. Test harness dependencies
were isolated from application dependencies and removed after qualification.
Affected Ruff lint/format and whitespace checks pass.

Installed-browser controlled fixtures pass GET/form/JSON Unicode POST, same-context
cookies, 303/307/308 body/method behavior, cross-origin credential stripping,
actual 422/503 responses and explicit one-replay handling. Script fixtures pass
initialization, awaited output, native input, main-document binding isolation,
CSP behavior, pre-transfer capture, navigation-retained output, cancellation,
budget handling and cleanup. Actual HTTP tests prove FIFO, cancelled waiters with
zero submissions, the 16-waiter bound/503, responsive readiness, duplicate-ID 409,
moving feedback and removal of finished identities. API qualification measured
843599872 bytes and 239 PIDs, with zero OOM/PID-limit events; the separate script
fixture measured 817508352 bytes and 300 PIDs. These are observed peaks, not
reservations or universal maximum requirements.

Live original-endpoint Uptodown verification resolved Showly file `1220892131`,
captured the attachment before transfer, and downloaded the original APK through
native HTTP: status 200, 12004991 bytes, SHA-256
`f0fac7fc5474168ca982fd220361f3bbb76d4f4f3ed9e89cf03d2465d2b77074`.
This is a fresh successful Turnstile/browser flow on this occasion, not a promise
that every future challenge will accept the browser.

Current deployment:

- Image: `sha256:c4d4b0cd1851cc9d222a7ed1fe3bb4c956abc10b8fd4363043edf505166b3b2d`.
- Source label: `source-sha256:6daa5767c2bb02a8e9d1ee5c282ed5f61d5b92de1d357bd66fef08f2d168c6c4`.
  This hashes compact sorted JSON mapping each shipped main/src/adapter Python
  path to its SHA-256 after CRLF-to-LF normalization. Installed files match that
  manifest. Test-only `runtime/__init__.py` is not shipped or included.
- Original localhost/Docker/Tailscale port 8191, private routing, network, DNS,
  environment mappings, one CPU, 2 GiB without extra swap, 512 PIDs, non-root,
  read-only/capability restrictions, tmpfs/shared-memory/log bounds, restart policy
  and browser-free health configuration are unchanged.
- Prowlarr retains image `sha256:bb59a065e316bc9f66af4bc2906c70f8a155c924381a3e83cbbc48dc155e4b25`
  and its original container identity. Proxy ID 1 test returns 200, with
  `waitForQueue=true`, execution budget 120 seconds and original Byparr host.
- The updater still matches SHA-256
  `e038e9c12e41f8d045c041d69a2db1267bbaaac8df271dac9637baf1cc366bda`;
  stock registry replacement remains excluded for both custom pins.

Two operator verification errors exercised recovery before live acceptance:
the first manifest incorrectly included an unshipped test-only file; the second
compared environment list order instead of mappings. Both restored the previous
qualified image/configuration and verified a real browser request. After fixing
those checks, the final candidate passed installed-source and environment checks,
Prowlarr and Uptodown; no application changes were needed for either recovery.

Reviewed remote cleanup removed 646 staging files (7630758 bytes), their empty
directories and the unused superseded image `7da2c6b4295b`; no broad Docker prune
was used. Local transaction `51aa63db09206f88432f498593c3fb1e` removed the dedicated
scratch/cache/APK tree with no exclusions, failures or residual files. Exact
hard-link names were authorized without deleting external names. The earlier
unused stricter review was discarded. Compact server evidence remains at
`/opt/byparr/maintenance-20261012-evidence.json`, and private qualification/live
evidence is under repository `local-evidence/maintenance-20261012`.

After cleanup the original HTTPS readiness endpoint returns 200, and a fresh
browser GET returns API ok, target 200 and the expected document. Docker reports
healthy, zero restarts and no OOM kill. There are no unresolved verification
blockers or tracked deferrals. Implementation commit `3ee93e4` is verified on
origin/custom-post, including delivery of the earlier verified Prowlarr client
commit `703df0d`. GitHub Actions remain disabled. The final read-only server check
confirms the new image is healthy with zero restarts/OOM and the original Prowlarr
identity/image; host memory PSI averages are zero. Both stages are COMPLETE;
M1-M4 are satisfied, with the runtime exclusions above stated explicitly.

## Weekly review, 2026-10-19

Reviewed upstream `4e4e76f..5c3681129d02c849b50bfd621c1333cc8d51ce10`:
`405a45b` updates Playwright to 1.64 and `5c36811` updates test-only httpx2/httpcore2
to 2.14. The complete delta changes only dependency declarations and their lockfile;
there is no application, adapter, admission or consumer fix to integrate into the
qualified immutable runtime. The runtime-upgrade exclusions above still apply.
No application/deployment configuration or live service was changed, and no
build, restart, replacement or recovery was needed. The original HTTPS endpoint
passed browser-free readiness and a fresh browser GET (API ok, target 200,
expected document). No new actionable condition or task-generated scratch exists.

## Weekly review, 2026-10-26

Reviewed upstream `5c36811..96e49b71a18f1cd8cb8ae1779f3de9076b6a22ee`:
`94ae1e7` and `96e49b7` update test-only httpx2/httpcore2 through 2.16. The complete
delta affects only test dependency declarations and lockfile package records;
application, browser, adapter, admission and consumer code are unchanged. Retain
the test-client versions used by the existing qualification profile, consistently
with the previous review; these updates supply no production behavior change to
deploy. No build, restart, deployment, release or recovery was performed. Original
HTTPS readiness and one fresh browser GET passed (API ok, target 200, expected
document). No production configuration or saved consumer settings were edited,
and no expendable task scratch was generated.

## Weekly review, 2026-11-02

Authorization remains already_authorized. Review range:
`96e49b71a18f1cd8cb8ae1779f3de9076b6a22ee..3d34b33ff82ec6e087eb21dd7449efee2062960a`.
The worktree was clean and origin/custom-post matched the verified November 1
repair before this review. That deployed repair and current pins are authoritative
in `apkmirror-profile-spec.md` and `compose.production.yaml`; this review must
preserve its classifier and validated atomic GeoIP publication patch as well as
the earlier POST/script/queue/Prowlarr contracts.

Current maintenance acceptance:

- W1: Review the complete upstream delta, integrate applicable changes and
  record precise provenance/exclusions without changing the qualified runtime.
- W2: Verify the changed lock record against upstream and unchanged runtime
  inputs. Verify original-endpoint readiness and a real safe browser GET. Read
  back deployed image/resources and Prowlarr's pin/settings/update exclusion
  through the existing authenticated administration channel.
- W3: Commit/push verified preparation, clean exact task scratch and record any
  external impediment accurately. No unnecessary rebuild, restart or replacement
  for a test-only dependency update; no new rollback image or unrelated upgrade.

| Stage | Status | Criteria | Evidence / remaining acceptance |
| --- | --- | --- | --- |
| Weekly compatible integration and verification | COMPLETE | W1-W3 | Lock update delivered in 4127ca0; cleanup complete; the Nov 6 authenticated repair's image/resource/Prowlarr/update-exclusion verification closes the former W2 blocker |

`6be4b57` is selected for the test dependency setuptools 84.0.0 -> 84.2.1.
Its title says 84.1.0, but the actual reviewed patch installs 84.2.1; use the
actual artifact/version hashes. Upstream PR 442 describes
[GHSA-xmj3-9gf7-h52w](https://github.com/pypa/setuptools/security/advisories/GHSA-xmj3-9gf7-h52w):
a Windows path escape when legacy wheel-as-egg installation processes crafted
namespace metadata. This test/build dependency update is applicable to the
Windows development checkout; it does not establish exposure of the Linux
production service and does not change its immutable image. No exploitation
probe or dependency installation is required for this lock-only integration.

`3d34b33` updates test-only pytest 9.1 -> 9.2. Retain the previously qualified
test runner rather than broadening this maintenance into a test-toolchain upgrade.
No upstream application, browser, adapter, admission or client code changed.
Review through upstream main is selective integration, not a claim of full merge.

The exact setuptools package record matches upstream, including the locked wheel
SHA-256 `ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2`.
Parsed TOML comparison proves every other lock package/metadata record and all
application, runtime, production Compose and client inputs remain unchanged.
Original HTTPS readiness and a fresh safe browser GET passed (API/target 200,
expected Example Domain document). Private verification receipt:
`D:/Artifacts/Byparr/2026-11-02-maintenance/review-verification.json`.

The original HTTPS readiness endpoint currently returns 200. The supported
Proxmox SSH route instead requests a renewed Tailscale check before executing
the read-only Docker inspection; no alternate administration route or credential
change is attempted. Therefore fresh deployed image/resource/Prowlarr checks
remain unverified. No administrative server command, deployment or recovery has
been performed. Both task-owned pending SSH checks were closed; no waiting
administrative operation remains to be resumed or duplicated.

External blocker recorded November 2: W2's fresh Docker image/resource and Prowlarr identity, settings
and updater-pin inspection cannot run until Tailscale SSH reauthentication for
root@100.74.127.101 is completed. Overall maintenance verification remains
incomplete. Next action after authentication: inspect the actual existing Byparr
and Prowlarr deployments/settings/updater exclusions through pct exec 120; make
no replacement unless that inspection establishes a new actionable condition.
No fresh browser/runtime qualification or Uptodown download is required by this
test-only lock change. The November 1 runtime remains the intended deployment.
Debt assessment: exact upstream lock-record selection adds no runtime control
flow, adapter, queue owner or new abstraction; no consolidation is required.

No required work is deferred or dropped. W2 is parked on the external
authentication prerequisite, not classified as complete; no later stage is
active. Transaction `1c95265f540ca012752066b967daa6fa` removed both reviewed
scratch members (3064 logical bytes), without exclusions, errors or residuals;
the exact E: scratch root is absent. Only the compact review/cleanup receipts
remain intentionally in the D: evidence folder. The recall helper again reported
SQLite `database is locked`; status confirms a stale, unlocked cache. No recall
refresh or SSH operation remains running. Visible history, current repository
diffs and live HTTP evidence were used instead of claiming fresh cached recall.

Resolved November 6 after the user completed the actual Tailscale authentication
check. The JavaScript/EdgeOne repair's installed-source/image/resource checks,
unchanged Prowlarr identity/start time/restart count/image and saved host/120-second
budget/waitForQueue settings, actual proxy test 200 and unchanged updater checksum
`e038e9c12e41f8d045c041d69a2db1267bbaaac8df271dac9637baf1cc366bda` satisfy W2.
The existing stock-registry exclusions and routing are preserved. Current Byparr
image/source pins are in `compose.production.yaml`; verification is recorded in
`javascript-interstitial-spec.md` and its private delivery receipts. W1-W3 are
now satisfied; no weekly maintenance blocker or tracked deferral remains. This
resolution did not perform a dependency/browser/client upgrade or unrelated rollout.

## Weekly review, 2026-11-09

Authorization: already_authorized. Review range:
`3d34b33ff82ec6e087eb21dd7449efee2062960a..c81385f59ec978ef81909a273e514ca6d9ace2a9`.
Preflight worktree is clean; local/origin custom-post both identify `0f3fa0f`.
The November 6 immutable APKPure/EdgeOne deployment and all existing browser,
POST, scripting, admission/feedback and Prowlarr contracts remain authoritative.

Acceptance:

- N1: Review every upstream change and integrate compatible source changes with
  exact provenance; document runtime-dependent exclusions without claiming a merge.
- N2: Verify selected workflow pins against upstream and unchanged runtime inputs.
  Inspect the actual original endpoint with a safe browser GET and browser-free
  readiness. Verify installed image/resources/security/routing, original Prowlarr
  pin/identity/settings and updater protections through authenticated administration.
- N3: Commit/push the verified result, preserve disabled external publication and
  remove exact expendable scratch. Avoid replacement/recovery or a new image when
  application, runtime, adapter, client and production configuration are unchanged.

| Stage | Status | Criteria | Evidence / remaining acceptance |
| --- | --- | --- | --- |
| Compatible review, verification and source delivery | COMPLETE | N1-N3 | Upstream selection verified and pushed in fb5f2ed; actual original endpoint/Prowlarr/pins/protections pass; exact cleanup applied; no runtime replacement needed |

Blockers: none. Tracked deferrals: none. N1-N3 are satisfied and verified.

Review decisions:

- `93ffe3e` and `d28db93`: select the immutable action revisions and cosign-installer
  4.1.3 in the two existing Docker workflows. These files match upstream exactly;
  triggers, permissions, steps and publication policy are otherwise unchanged.
  Repository Actions remain disabled; no dispatch or external release is authorized.
- `406ad42`: exclude the GeoIP warm-up/memoization implementation tied to
  invisible-core 49.46+/55.50 private seams and three-argument `prepare_session_geo`.
  Production remains on 20.15.0 with the inspected two-argument API and existing
  validated atomic cache patch. Importing the newer `SessionLocale`/`SessionGeo`
  assumptions would break that qualified runtime; no current failing lookup or
  performance bottleneck establishes a reason to backport new caching machinery.
  Retain current browser-free readiness semantics rather than add startup network
  dependencies. Its associated newer-runtime tests/docs are not independently
  applicable to this deployment.
- `b041dd2`: the subreaper flag addresses tini when it is not PID 1 in shared-PID
  pods. Actual production `/proc/1/cmdline` is tini; upstream explicitly says the
  flag changes nothing at PID 1. This private deployment has no shared-PID pod.
  No rebuild or dormant Dockerfile change is needed for that absent topology.
- `c18a7aa`: production already mounts only bounded writable cache subdirectories,
  preserving the baked browser under /cache; generic fork Compose has no /cache
  tmpfs. Do not import upstream's unrelated generic Compose sizing/image defaults.
- `03b19d5`: retain the fork's existing Renovate policy; do not bind it to an
  upstream-owner shared preset or broaden automatic update policy.
- `3e8c09e` and `c81385f`: dependency/lock refreshes, including FastAPI 0.162 and
  the newer invisible-core tree, are not qualified production runtime upgrades.
  Retain the documented immutable browser/runtime and test profile. The new
  Ubuntu/uv image pins in `93ffe3e` target the excluded Ubuntu 26.04 build path;
  the custom runtime base is already pinned by immutable digest.

No application, adapter, admission or client correction is being omitted from
the qualified runtime; the upstream fixes above address different dependency
interfaces/topology. Current runtime health is being verified rather than inferred
from those exclusions. No production mutation or recovery has been performed.

Verification: selected workflow files match upstream byte-for-byte after newline
normalization. Removing only `uses:` references makes them identical to the
pre-maintenance files; all changed action references are exact 40-character
commit pins. The unchanged upstream `docker/login-action@v4` references remain
outside that selected pin delta. Actual repository Actions permission is
`enabled=false`; no workflow was enabled or dispatched. All application/runtime,
adapter, lock, client and production Compose inputs are unchanged.

Original-endpoint safe GET UUID `cac07c8b-acc1-4068-8e8c-b61059dc48be` returned
API/target 200 and the expected Example Domain document. Completed request feedback
is 404; final browser-free readiness is healthy/idle with zero queued operations.
Docker image `38c5c5c3910d` remains healthy with zero restarts/OOM. Exact production
Compose, one CPU/2 GiB/no-extra-swap/512 PIDs, private binding/network/DNS,
non-root/read-only/capability and log protections match the accepted configuration.
Tini is confirmed PID 1. Prowlarr's actual proxy test returns 200; original
container/image/start time/restart count, saved host, waitForQueue=true and
120-second execution budget are unchanged. No client rebuild or changed admission
requires another held-queue qualification; those paths and the runtime are unchanged.
No runtime/adapter change requires a fresh Uptodown download in this review.

The former updater-checksum assertion found a separately maintained, newer
Saturday launcher rather than a solver defect. It now delegates to qualified
music-maintenance release `2026.11.07.3`, sharing the existing maintenance lock.
The actual launcher SHA-256 is
`c7105c12012e45f9a0260e29c04395d6acb21a389a9101e2ea32c36fcce3c478`.
Inspected implementation selects only manifest `containers`; Byparr/Prowlarr are
absent from that set and present in `separate_owners` with current image/start
identities and an observe-only/no-registry-pull contract. The pinned Prowlarr
Compose still has `pull_policy: never`. Preserve that owner's workflow; the
updated client runbook records this handoff instead of reinstalling the obsolete
shell implementation. No unsafe updater condition remains.

Private verification receipt:
`D:/Artifacts/Byparr/2026-11-09-maintenance/verification.json`.
Temporary operator script/input: `E:/Temp/byparr-maintenance-20261109`, cleanup
transaction `cc2c0836f3133a4b1a15807f939b6884`. Original verification process
83859 completed successfully. The initial operator check stopped at the changed
updater checksum after a completed safe GET; investigation established the new
manifest protections, and the final check uses that inspected contract. No service
replacement or rollback was performed, and no ambiguous operation was replayed.

Debt assessment: source changes only pin existing action references and update
maintenance/runbook provenance. No application control flow, state owner or
abstraction changes; no consolidation is required. The source-only selected scope
needs neither a container build nor a runtime release/redeployment. Existing
private delivery remains the qualified November 6 image.

Reviewed exact cleanup transaction `cc2c0836f3133a4b1a15807f939b6884` is applied:
three entries (the two expendable files and task directory), 10075 logical bytes,
no exclusions/errors. The exact E: root is absent. No Docker staging, test
container, volume, new image or recovery artifact was created by this review.
Compact `verification.json`, `browser-proof.json`, `cleanup.json` and the launcher
preflight receipt remain under the D: evidence directory for maintenance provenance.

Final reconciliation: N1 is satisfied by the complete reviewed range, exact
selected upstream workflow files and explicit exclusions. N2 is satisfied by
inspected source comparisons, original-endpoint browser/readiness/feedback and
actual installed-resource/Prowlarr/updater-manifest verification. N3 is satisfied
by applied exact cleanup and commit `fb5f2edce92cdac42e1c13a3855b82ef89f228b4`,
pushed and independently read back from origin/custom-post. No current actionable
availability/data-integrity defect or external blocker was found. Production
remains on the accepted private image; no deployment, restart, recovery or external
release occurred. This final documentation-only reconciliation leaves all runtime
evidence applicable and requires no repeated browser qualification.

## Weekly review, 2026-11-16

Authorization: already_authorized weekly maintenance. Origin/custom-post matches
`6d8852dbe649fe0e1634da0948627685c8e94986` at clean preflight. Freshly fetched
upstream main remains `c81385f59ec978ef81909a273e514ca6d9ace2a9`: no new commits
since the November 9 complete selective review. Its recorded integration and
runtime-dependent exclusions remain applicable. There is no new source patch to
build, qualify or deploy, and no reason to repeat unchanged runtime/adapter or
queued-client acceptance suites. Repository Actions remain disabled.

Current review checks original-endpoint safe browser GET, browser-free readiness
and removal of completed UUID feedback; authenticated image/resource/security/
routing and Prowlarr identity/settings/pin/proxy verification; current updater's
separate-owner protections. Read-only operator:
`E:/Temp/byparr-maintenance-20261116/verify.py`, using existing `tools/remote_ct.py`.
Its original operations will be observed to completion; no restart, replacement,
registry update or new browser instance outside ordinary admission is planned.
Retained verification receipts: `D:/Artifacts/Byparr/2026-11-16-maintenance`.
Exact scratch cleanup transaction: `34970c81a3bcd4310c79f2827ca56868`.
Live verification and exact cleanup passed. Only this maintenance record and
the client runbook changed; application, runtime, adapter, dependency, client
and production deployment inputs remain untouched.

Fresh original HTTPS request UUID `bec163be-b3ba-41d6-9b6e-287e7e385826`
returned API/target 200 and the expected Example Domain document. Its completed
UUID feedback returns 404. Browser-free readiness is healthy with zero queued
operations; active consumer browser work may continue normally. The accepted
Byparr image, container/start identity, zero restarts/no OOM, exact production
Compose, one CPU/2 GiB/no-extra-swap/512 PIDs and security/log/private network/DNS/
8191 protections are unchanged. Prowlarr's real proxy test returns 200 with its
original container/image/start identity, saved host, 120-second execution budget
and waitForQueue=true retained. Its immutable Compose pin and pull_policy remain.
No client rebuild, admission/runtime/adapter update or new Uptodown qualification
was necessary for this no-change review. Original verification session 28982
completed successfully; evidence is saved in `verification.json`.

The independently maintained Saturday launcher now selects qualified music
maintenance release `2026.11.13.1`, SHA-256
`a8f8eb93b371497c95dd42676a1d697c964cfe8cae1cf7fc952ffd503ea01d32`.
Inspected source still selects only managed manifest containers. Byparr/Prowlarr
are absent from that set and preserved as separate owners with their actual
qualified images/start identities. No installer, schedule or updater configuration
was changed; the client runbook records the fresh protected-owner verification.

The initial preflight used an ambiguous PATH Python resolving to SVP's isolated
embedded interpreter, which could not import the Inspector's sibling theme.py.
The module exists; resolving and using the shortcut's actual Scoop Python sibling
restored the existing Inspector CLI. No source repair, environment change, security
policy rejection or alternate access path was needed. Operator execution used
that explicit interpreter too. The retained preflight report is diagnostic only.

Exact cleanup transaction `34970c81a3bcd4310c79f2827ca56868` is applied: the two
reviewed expendable files and their directory were removed (7173 logical bytes),
with no exclusions, errors or residual root. Compact browser/server/preflight/
cleanup receipts remain in the D: maintenance evidence folder. No task container,
volume, image, remote staging or rollback snapshot was created. No production
restart, deployment, recovery or external release occurred. No current actionable
availability/data-integrity defect, required repair or external blocker was found.
The November 6 private release remains healthy and accepted. This no-change
review needs no formal implementation stage or new qualification/release cycle.

## Weekly review, 2026-11-23

Authorization remains already_authorized. Clean preflight and freshly fetched
origin/custom-post both identify `4555203e2a741587a9d3b5f59b61a7c1421501a8`.
Freshly fetched upstream main remains `c81385f59ec978ef81909a273e514ca6d9ace2a9`,
with no new commits since the November 9 complete review. The recorded selective
integration and exclusions still apply. There is no new source patch to build,
qualify or deploy; Actions remain disabled. Application/runtime/adapter, POST,
scripting, admission/feedback and Prowlarr contracts/pins are unchanged.

Read-only verification uses `E:/Temp/byparr-maintenance-20261123/verify.py` and
`remote.py`, through the existing authenticated `tools/remote_ct.py` route.
The original HTTPS GET and Prowlarr proxy test use ordinary browser admission.
The local validation job uses the installed Pipeline gate with a 256 MiB tree
limit; its required D: scratch is `D:/Temp/byparr-maintenance-20261123/pipeline`.
Retained receipts: `D:/Artifacts/Byparr/2026-11-23-maintenance`. Exact scratch
cleanup transaction: `52206f684cc67f540ed4723cf37b2372`. Live verification,
gate tree-exit inspection and exact cleanup passed. Only this maintenance record
and the client runbook changed; all runtime and deployment inputs are unchanged.

Fresh original HTTPS request UUID `2ceb9171-4cc7-493c-b933-edcb98f574ad` returned
API/target 200 and the expected Example Domain document; completed UUID feedback
returns 404. Browser-free readiness is healthy with zero queued operations while
ordinary consumers continue. Actual Byparr image/container/start identity, zero
restarts/no OOM, exact Compose, one CPU/2 GiB/no-extra-swap/512 PIDs and existing
security/log/private port/network/DNS protections match accepted production.
Prowlarr's real proxy test returns 200; original container/image/start identity,
saved host, waitForQueue=true, 120-second execution budget and immutable pin with
pull_policy: never are unchanged. No client/runtime/adapter/admission change
requires a rebuilt client, held-queue qualification or fresh Uptodown download.

The independent Saturday updater now selects qualified release `2026.11.18.1`,
launcher SHA-256
`c402ae5eee7dac36470bc6dc0fa5923eb44d31a08a4acf2a79c9c849515046f7`.
Its inspected implementation still selects managed manifest containers only;
Byparr and Prowlarr are excluded and listed as separate owners with exact current
image/start identities. No updater, schedule or unrelated service was changed.

Original Pipeline ticket `de20a56d1f007bcb15d699e400c4a6f5`, exec session 2095,
completed with workflow/native exit 0, failure=null and tree_exit_verified=true.
Actual script assertions and stdout were inspected; stderr is empty. The local
tree peaked at 69214208 bytes within its 256 MiB cap. These limits do not replace
the unchanged remote solver cap. `verification.json` and the compact pipeline
receipt retain the accepted results; temporary source/logs have no live consumer.

Reviewed cleanup transaction `52206f684cc67f540ed4723cf37b2372` is applied:
eight entries (five files and three directories), 9293 logical bytes, no
exclusions/errors. Both exact E: and D: scratch roots are absent. No task Docker
container/volume/image, remote staging or recovery snapshot was created.
No deployment, restart, recovery, external release or unrelated update occurred.
There is no new actionable availability/data-integrity defect or external blocker.
The accepted November 6 private image remains in service; this no-change review
needs no formal implementation stage or new release/qualification cycle.

## Weekly review, 2026-11-30

Already-authorized maintenance. Preflight worktree is clean and freshly fetched
origin/custom-post matches `9c1f1921f8cebc4bbeca9261056e5e1e4c85506f`.
Freshly fetched upstream main remains `c81385f59ec978ef81909a273e514ca6d9ace2a9`:
no new commits since the complete November 9 review. Existing provenance and
runtime-dependent exclusions remain applicable. No application/runtime/adapter,
admission/feedback, POST, scripting or client change needs integration or deployment.
Actions remain disabled. The private November 6 image is still the accepted pin.

Live verification uses disposable `verify.py`/`remote.py` under
`E:/Temp/byparr-maintenance-20261130` and the existing `tools/remote_ct.py` route.
The finite local Pipeline job declares a 256 MiB tree cap; its required D: scratch
is `D:/Temp/byparr-maintenance-20261130/pipeline`. Both roots belong to cleanup
transaction `554e2803b6bcd72d18cea4f92743ee21`. Compact results are retained at
`D:/Artifacts/Byparr/2026-11-30-maintenance`. Original-endpoint GET/UUID completion,
readiness, protected Prowlarr/settings/proxy and actual deployment/update-exclusion
checks, gate tree exit and exact cleanup passed. Only this maintenance record
changed; no runtime source/configuration changed.

Fresh original HTTPS request UUID `bf5139c3-f438-46f8-bc8d-7d33caa9761e`
returned API/target 200 and the expected Example Domain document; completed
request feedback is 404. Browser-free readiness returns healthy with zero queued
operations while existing consumers continue. Actual Byparr image/container/start
identity, zero restarts/no OOM, exact Compose, one CPU/2 GiB/no-extra-swap/512 PIDs,
security/log/private port/network/DNS protections match accepted production.
Prowlarr's actual proxy test returns 200; its original pinned image/container/start
identity, saved host, waitForQueue=true and 120-second execution budget remain.
Its immutable Compose pin and pull_policy: never are preserved. No client rebuild
or admission/runtime/adapter change requires new held-queue or Uptodown qualification.

The independent Saturday updater remains on qualified release `2026.11.18.1`,
launcher SHA-256
`c402ae5eee7dac36470bc6dc0fa5923eb44d31a08a4acf2a79c9c849515046f7`.
Its inspected implementation selects managed manifest containers only; Byparr
and Prowlarr remain excluded, with their actual image/start identities retained
as separate owners. No updater, schedule or unrelated service was changed.

Original Pipeline ticket `b0bba75f59e361703a64fda3dd3c5de4`, exec session 64107,
completed with workflow/native exit 0, failure=null and tree_exit_verified=true.
Inspected actual assertions/stdout pass; stderr is empty. The local process tree
peaked at 68009984 bytes under its 256 MiB cap. Remote solver bounds are unchanged.
`verification.json`, browser proof and the compact gate receipt retain the results.

Exact cleanup transaction `554e2803b6bcd72d18cea4f92743ee21` is applied: eight
reviewed entries (five files, three directories), 9371 logical bytes, no exclusions
or errors. Both exact scratch roots are absent. Compact verification, gate,
preflight and cleanup receipts remain in the retained D: evidence directory.
No Docker task container/volume/image, remote staging or recovery artifact was
created. No deployment, restart, recovery, external release or unrelated service
upgrade occurred. No current actionable availability/data-integrity defect or
external blocker was found. The accepted private release remains in service;
this no-change review needs no formal implementation stage or new release cycle.

## Weekly review, 2026-12-07

Authorization: already_authorized seamless maintenance. Clean preflight and
origin/custom-post identify `fc93a9222df6e46a53e2c2647174e31bc6c151b8`.
Review range: `c81385f59ec978ef81909a273e514ca6d9ace2a9..d2db622b3bed759807cc588756c6e7bad5fc5fd4`.
The entire delta is upstream `d2db622` / PR 464: the lxml-html-clean package
record 0.4.6 -> 0.4.7. Select that exact record into the fork's older 0.4.5 lock;
do not import previously excluded runtime/dependency upgrades with it.

Primary advisories describe non-default Cleaner configurations:
[GHSA-vfhw-gfwp-vxfj](https://github.com/fedora-python/lxml_html_clean/security/advisories/GHSA-vfhw-gfwp-vxfj)
and [GHSA-5gvf-7wqf-r4cv](https://github.com/fedora-python/lxml_html_clean/security/advisories/GHSA-5gvf-7wqf-r4cv).
They concern retained raw-text comments and script-bearing attributes when
safe-attribute filtering is disabled. A package version alone does not establish
an exposed Byparr sanitizer boundary. Inspect the installed imports/call paths
before deciding whether the immutable production runtime needs replacement.

Acceptance:

- D1: Match the selected complete package record/hashes to upstream 0.4.7 and
  prove every other parsed lock record and all runtime/application/client inputs
  unchanged. Preserve complete upstream provenance and previous exclusions.
- D2: Inspect installed package versions, Cleaner usage and actual Byparr/trafilatura
  extraction boundary. Correct any evidenced affected live path; do not infer
  exposure or clearance from version alone. Verify original endpoint GET/UUID,
  readiness, image/resources/protections, Prowlarr pin/settings/proxy and updater
  exclusions. Runtime changes, if required, retain all existing qualification gates.
- D3: Commit/push the verified result and clean exact task scratch. No unnecessary
  rebuild, restart, image or recovery artifact for a lock-only change; preserve
  authenticated administration, original endpoint and private delivery policy.

| Stage | Status | Criteria | Evidence / remaining acceptance |
| --- | --- | --- | --- |
| Compatible security lock integration and preservation verification | COMPLETE | D1-D3 | Exact lock selection, installed-path/live preservation checks, cleanup and source synchronization verified; no runtime replacement required |

Blockers: none. Tracked deferrals: none. D1-D3 are satisfied and verified.
Read-only operators will use `E:/Temp/byparr-maintenance-20261207` and the existing
`tools/remote_ct.py` route. Local validation uses Pipeline with a 256 MiB tree cap
and required D: scratch `D:/Temp/byparr-maintenance-20261207/pipeline`.
Cleanup transaction: `0ba6dd14d11b442d673a2ae716b52d6d`. Retained receipts:
`D:/Artifacts/Byparr/2026-12-07-maintenance`. No live mutation has occurred.

D1: parsed TOML comparison matches the entire selected 0.4.7 record to upstream,
including wheel SHA-256
`f93785f536c0a3fd595dabf9fc00aea2d1538ca7953227933576a3586f6f77e5`.
All other parsed lock entries/metadata and all application/runtime/client and
production configuration inputs are unchanged. This updates development/build
resolution; it does not claim that production installed packages changed.

D2: actual installed versions remain lxml-html-clean 0.4.5, lxml 6.1.1,
trafilatura 2.2.0 and Invisible Playwright 0.7.2. Import tracing finds Cleaner
loaded indirectly through jusText's module import, not an application sanitizer
call. Installed Byparr/trafilatura source has no Cleaner invocation; trafilatura's
custom jusText path calls paragraph classification directly, bypassing jusText's
preprocessor. A guarded installed-runtime check exercises both Byparr's actual
`_extract_content` and custom jusText fallback with a Cleaner constructor trap:
zero constructor calls, default txt output and expected article text. Raw `/v1`
HTML remains untrusted source content, not a sanitized-HTML promise. These two
advisories therefore do not expose an affected sanitizer boundary in the current
service; a production dependency/browser replacement is not required for this
lock-only selection. Do not equate imported code with a demonstrated vulnerability.

Fresh original HTTPS GET UUID `c6bd6467-85d6-4c5c-8560-a6b94d327d17` returns
API/target 200 and the Example Domain document; completed UUID feedback is 404,
and browser-free readiness is healthy/idle with zero queued operations. Actual
Byparr image/container/start identity, exact Compose, one CPU/2 GiB/no-extra-swap/
512 PIDs and security/log/private port/network/DNS bounds match accepted production.
Prowlarr's actual proxy test is 200 with its original image/container/start identity,
host, 120-second execution budget and waitForQueue=true unchanged. Its immutable
pin/pull_policy and updater's separate-owner exclusions are preserved. The updater
still selects qualified `2026.11.18.1`, launcher SHA-256
`c402ae5eee7dac36470bc6dc0fa5923eb44d31a08a4acf2a79c9c849515046f7`.
No client, admission, runtime or adapter change needs new held-queue or fresh
Uptodown qualification. No production mutation, restart or recovery occurred.

Accepted Pipeline tickets `15c9fe6a00ccb9769f7e5c7f03d32326` (session 66220) and
`cb26313afe56258c35341f089cb9526c` completed with actual assertion/workflow exit 0,
failure=null, empty stderr and verified process-tree exit. Local tree peaks were
62287872 and 50847744 bytes under 256 MiB caps. Earlier completed diagnostic jobs
disproved a no-import assumption, then exposed an operator-only FastAPI route
census error; neither reached the proxy/browser requests or mutated production.
Their concrete outcomes are retained in the compact pipeline receipts; there is
no uncertain operation to replay. `source-proof.json`, `verification.json` and
`sanitizer-boundary.json` retain the acceptance evidence.

Debt assessment: exact dependency lock selection and maintenance provenance add
no runtime control flow, state owner, retry, bypass or abstraction. No consolidation
is needed. No runtime release/redeployment or permanent recovery image is required.

D3 cleanup: exact transaction `0ba6dd14d11b442d673a2ae716b52d6d` is applied;
17 reviewed entries (14 files, three directories), 23174 logical bytes, no
exclusions/errors. Exact E: and D: scratch roots are absent; all original owned
process trees have exited. Compact review/source/runtime/live/boundary/pipeline/
cleanup evidence remains in the retained D: directory. No task Docker container,
volume, custom image, remote staging or recovery snapshot was created. No external
release or unrelated service upgrade occurred. No required repair or live delivery
blocker remains. Implementation commit `ca0e6dd3b6f5e41b6014d803f73d0affc7097953`
was pushed and independently read back from origin/custom-post. D1-D3 final
reconciliation is complete. Production intentionally retains its qualified
immutable runtime; this is a verified lock-resolution update, not a claim that
production installed lxml-html-clean 0.4.7. Documentation-only closure leaves
the inspected source/runtime/live evidence applicable.

## Weekly review, 2026-12-15

Already-authorized maintenance. Clean preflight and freshly fetched
origin/custom-post match `b0f7793c292dc7d7ef9c41ad343366e11a7992e6`.
Freshly fetched upstream main remains `d2db622b3bed759807cc588756c6e7bad5fc5fd4`;
there are no new commits beyond the fully reviewed December 7 lock integration.
The recorded selective integration and runtime-path assessment remain applicable.
No application/runtime/adapter/client/admission change requires a build, runtime
qualification or deployment. Repository Actions remain disabled.

Read-only operators `verify.py`/`remote.py` use
`E:/Temp/byparr-maintenance-20261215` and existing `tools/remote_ct.py` transport.
The local finite validation uses Pipeline with a 256 MiB tree cap and required
D: scratch `D:/Temp/byparr-maintenance-20261215/pipeline`. Exact cleanup transaction:
`1eaebc2a0fa4f2bc5a897b4f4cc56fe0`. Retained receipts:
`D:/Artifacts/Byparr/2026-12-15-maintenance`. Original-endpoint/UUID and Prowlarr
preservation checks, actual protections/update exclusions, verified gate tree
exit and exact cleanup passed. Only this maintenance record changed; runtime
source/configuration and all dependency/client pins remain untouched.

Fresh original HTTPS GET UUID `80aa11b1-a39b-4d46-88bf-71facefcd9b7` returned
API/target 200 and the Example Domain document; completed UUID feedback is 404.
Final browser-free readiness is healthy/idle with zero queued operations. Actual
Byparr image/container/start identity, zero restarts/no OOM, exact production
Compose, one CPU/2 GiB/no-extra-swap/512 PIDs and security/log/private binding/
network/DNS protections match accepted production. Prowlarr's actual proxy test
returns 200 with original image/container/start identity, saved host, waitForQueue
and 120-second execution budget unchanged; its immutable pin/pull_policy remain.
Updater `2026.11.18.1` and launcher hash
`c402ae5eee7dac36470bc6dc0fa5923eb44d31a08a4acf2a79c9c849515046f7` are unchanged.
Inspected selection still excludes Byparr/Prowlarr from managed containers and
preserves exact separate-owner image/start identities. No updater or unrelated
service was changed. No runtime, adapter, admission or client change requires
new Uptodown or held-queue qualification.

Original Pipeline ticket `34119b7492335faa373a154525fe6c86`, exec session 37927,
completed with workflow/native exit 0, failure=null and tree_exit_verified=true.
Actual assertions/stdout pass and stderr is empty; local tree peak 67821568 bytes
is within its 256 MiB cap. `verification.json` and the compact pipeline receipt
retain the results; temporary sources/logs have no live consumer.

Exact cleanup transaction `1eaebc2a0fa4f2bc5a897b4f4cc56fe0` is applied: eight
reviewed entries (five files, three directories), 9366 logical bytes, no exclusions
or errors. Both exact E: and D: scratch roots are absent; all owned process trees
have exited. Compact verification/gate/preflight/cleanup receipts remain in the
D: evidence directory. No task Docker container/volume/image, remote staging or
recovery snapshot was created. No deployment, restart, recovery, external release
or unrelated upgrade occurred. No current actionable availability/data-integrity
defect or external blocker was found. The accepted private release remains in
service; this no-change review needs no formal implementation or release stage.
