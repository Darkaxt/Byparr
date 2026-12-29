# Upstream review, 2026-12-29

Reviewed upstream main through
`6fa872d8c79e93757ea18744e61d8ab992ec46ee`, following the previous reviewed
`d2db622b3bed759807cc588756c6e7bad5fc5fd4`. This is a review boundary, not a
claim that the intervening upstream changes were merged.

The clean local checkout was fast-forwarded to the existing origin/custom-post
`357c8a3c0eea6f6d7bcad0982cadaa34c4af9e30`. That includes the separately
delivered December 17–28 work and its production configuration. This maintenance
did not create or deploy those changes. The open issues concern separate optional
features; none is a weekly maintenance stage to take over.

## Selection and affected paths

The production build uses `Dockerfile.custom`, its immutable base, explicit wheel
overlays and three guarded runtime patches. Upstream's stock Dockerfile and
current dependency lock are not the production build inputs. Existing API
contracts and the qualified browser runtime remain the selection constraints.

| Upstream change | Relevant paths and selection |
| --- | --- |
| `99793ae`, `da4bf30`, `464130e`, merge `8958265`, `2c8fa97`: ARM64 engine packaging and runtime updates | Not selected for the existing amd64 service and immutable custom base. Applying the accompanying engine/private GeoIP API changes independently would not preserve the guarded adapter contract. No architecture migration is requested. |
| `cab77dd`: Python 3.15 and related dependency resolution | Not selected. The fork declares Python 3.14 and builds against its recorded immutable runtime. A stock lock replacement would also replace the separately qualified HTTP transport dependency selection. |
| `cae18da`: challenge recognition | Not integrated. The fork has its own document transition, scripted request and POST response handling. This review does not qualify replacement challenge handling or claim improved live challenge clearance. |
| `d536f94`: whole-request deadline | No duplicate wrapper selected. Browser `/v1` already has an outer cancellation boundary in `src/endpoints.py::_browse`; scripted requests have their own bounded transaction. `/load` and response send limits were separately delivered in the current origin history. Queue waiting must remain independent from the existing browser execution budget. This is source comparison, not a newly executed stuck-page test. |
| `26a42b8`: browser-free `/health` | Not selected as an incidental API change. Docker and operator readiness already use browser-free `/ready`; `/health` retains its existing browser check and user agent contract. No failing `/health` consumer was identified in this run. |
| `8183e6f`: optional telemetry setting | Not selected. Default behavior is unchanged upstream; introducing an additional browser preference option is not required for this maintenance. |
| `8396b9f`: arbitrary file responses as base64 | Not selected as a feature expansion. The fork has separately bounded PDF/EPUB/HTTP response paths and generic attachment URL capture. Changing supported formats and download/navigation handling would change those contracts. This review makes no new binary format compatibility claim. |
| `0747ecc`, `0229f70`, `95c1b37`: stock Docker layer optimization and driver dependency | Not selected for `Dockerfile.custom`, which reuses immutable installed browser/dependency layers. This run observed a successful browser request; it found no missing-driver startup failure in that production runtime. |
| `314152a`: optional concurrent-browser semaphore | Not selected. Default bounded single-browser FIFO admission already covers `/v1`, browser `/load` and EPUB work, including disconnects and UUID feedback. Another admission mechanism would not preserve these semantics; HTTP/relay limits are separate existing paths. |
| `121b29c`: invalid requests return 422 | Already addressed in the fork's `LogRequest` and request safety layer. Malformed JSON, decoding and model validation errors have a sanitized 422 path. Replacing it with upstream's detailed model error output would lose that established response sanitization. |
| `6fa872d`: uv release-age policy with browser-package exceptions | Not selected. The stated upstream problem is Renovate artifact resolution on its current dependency stack. This fork's Actions are disabled and its production build uses locked, hash-verified offline overlays; it does not run that upstream update workflow. |

No executable, dependency, adapter, admission, client or production configuration
change is selected by this review. No new capability is promised or deferred by
this record. The existing weekly maintenance automation remains the trigger for
reviewing subsequent upstream changes.

## Fresh preservation checks

The original HTTPS endpoint returned the Example Domain document with API
`ok`, target status 200 and UUID
`7af15f8c-4e3f-422b-831a-64ac67b0dc34`. Its completed queue feedback returned
404. Browser-free readiness returned `ok` before and after the operation, with
queue limit 16; other browser work remained active, so this is not an idle-state
claim.

The running Byparr image is
`sha256:89bddd2c70bb9e494231550ee1cb7688ba458e9292e68134232649562e422c8a`,
version `custom-post-relay-29326e0`, started December 28. Its recorded production
image, one CPU, 2 GiB memory with no extra swap, 512 PID cap, non-root/read-only
security, dropped capabilities, private port 8191, network, DNS, log limits and
browser-free Docker health check match the maintained configuration. Docker
reports healthy, zero restarts and no OOM kill.

Prowlarr retains its original image/container/start identity. Its actual
in-memory proxy test returned 200, and a before/after API read confirmed unchanged
saved proxy settings: original host, 120-second execution budget and
`waitForQueue=true`. Its immutable Compose pin and `pull_policy: never` remain.
The independently maintained updater still excludes both services from managed
container replacement; its selected release and launcher checksum are unchanged.

The 256 MiB Pipeline verification completed with exit 0, no failure, empty stderr
and verified process-tree exit. Compact private verification, policy inspection
and terminal receipts are retained outside the checkout. The policy inspection
reported no identified block with opaque parsing; it is not execution approval.

No candidate was built, and no deployment, restart, recovery or unrelated upgrade
was performed by this run. No new installed-adapter, held-queue or fresh Uptodown
qualification is claimed. This preservation check does not replace those required
gates for a future runtime or admission change. No rollback image or remote staging
was created.

Cleanup transaction `68901953481fbb95adf5eaf7842f8805` removed the exact spent
operator and Pipeline scratch roots after the owned process tree exited: eight
members, 7998 logical bytes, no exclusions or errors. Required compact receipts
remain retained; no task-generated temporary artifact or live operation remains.
