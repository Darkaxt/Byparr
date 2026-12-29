# Optional visual recognition and human-assisted challenges

Requested in [#43](https://github.com/Darkaxt/Byparr/issues/43): "Introduce a
provider-independent visual-recognition subsystem for browser workflows, including
user-authorized CAPTCHA testing and human-assisted challenge handling. Keep
recognition separate from browser navigation and transport so the core service
remains lightweight and existing consumers are unaffected." The owner accepted it
for implementation; demand is not a criterion.

Not based on another program. Status lives in the stage issues, not here.

## Boundary

- Recognition answers questions about images a caller sends. **The service never
  clicks, types, submits or decides anything on a page because of a recognition
  result**, and no code path leads from one to the other. Callers combine the two.
- A page is operated only by the existing challenge handling, by the caller's own
  script, or by a person through the assist view.
- Out of scope, by the issue: site-specific automation against third-party CAPTCHA
  or anti-bot controls. No solver for such a widget, no recipe, no prompt or label
  set for one, and no test against a public site.

## Requirements

### Hardening first

- **R1.1 Shutdown.** On SIGTERM the service stops accepting work, gives running
  requests a fixed time, then cancels them. Browser contexts, browsers, HTTP
  sessions and worker connections are closed before the process ends, within the
  stop period the Compose file allows. No Firefox process survives.
- **R1.2 Redirects** ([#53](https://github.com/Darkaxt/Byparr/issues/53)). A redirect
  to a visited URL after the cookies changed is not a loop. Loops still end after a
  fixed number of such returns.

### Recognition contract

- **R2.1 Endpoint.** `POST /v1/recognize` exists only when a backend is configured.
  Otherwise the route, the OpenAPI document and `/ready` are exactly as before.
- **R2.2 Classification.** `{"task":"classify","image":B64,"labels":[…]}` with 2 to 32
  distinct labels of at most 100 characters.
- **R2.3 Similarity.** `{"task":"similarity","image":B64,"candidates":[B64,…]}` with 1
  to 16 candidates.
- **R2.4 Limits.** PNG, JPEG or WebP, recognised by signature. At most 2 MiB per
  image and 4 MiB together, decoded. Unknown fields are refused.
- **R2.5 Outcome.** The answer has `outcome`: `recognized`, `uncertain` or
  `unsupported`; `scores`, one per label or candidate in request order, 0 to 1;
  `matches`, the accepted indexes; the backend's name and model; and `elapsedMs`.
  `matches` is empty unless the outcome is `recognized`.
- **R2.6 Uncertainty is decided in one place**, for every backend. `minScore`
  (default 0.6) and, for classification, `minMargin` over the second label (default
  0.1) must both be met. A similarity request matches every candidate that reaches
  `minScore`; none is `uncertain`.
- **R2.7 Failures are not outcomes.** 413 too large, 422 invalid request or image,
  408 deadline, 499 caller gone, 502 backend answered nonsense (wrong count, not
  finite, out of range), 503 queue full or backend unavailable.

### Backends

- **R3.1 Interface.** A backend has a name, the tasks it supports, `recognize`,
  `probe` and `close`. The endpoint knows no concrete backend. Adding one touches
  its own module and the configuration choice only.
- **R3.2 Mock.** Deterministic and in-process: scores come from a table keyed by the
  images' SHA-256. An unknown image scores 0 everywhere, so it is `uncertain`. It can
  be told to be slow, unavailable or wrong, for tests.
- **R3.3 Worker client.** Talks to a separate process over a Unix socket. One
  connection per job; closing it cancels the job.
- **R3.4 No new dependency in the core image**: no inference runtime, image
  library or model. No external inference service is needed or contacted.

### Worker

- **R4.1 Isolation.** Its own image and container: no network, read-only file
  system, no capabilities, no privilege gain, non-root, own CPU, memory and process
  limits. Models are mounted read-only.
- **R4.2 Engine.** The worker's engine is replaceable too. One real CPU engine is
  delivered: an ONNX image-text embedding model for both tasks. Its files are
  pinned by revision and SHA-256 and checked at start; a mismatch stops the worker.
- **R4.3 Untrusted images.** Dimensions are checked before pixels are decoded, at
  most 4096 per side and 16 megapixels. An unreadable image is an error of the
  request, never a crash.
- **R4.4 One job at a time.** Cancelling stops the inference. A job still running 5
  seconds after its deadline or its cancellation ends the worker process; its
  restart policy starts a fresh one.

### Resources and health

- **R5.1 Admission.** `RECOGNITION_ACTIVE` jobs run (default 1, at most 4) and
  `RECOGNITION_QUEUE` wait (default 4, at most 16); more get 503. Admission comes
  before the body is read, so refused requests cost no image memory. Reading the body
  may take 10 seconds.
- **R5.2 Deadline.** `maxTimeout` (default 10 s, at most 60 s) covers everything from
  arrival: queue, body, backend.
- **R5.3 Independence.** Recognition never takes or waits for a browser lease, and a
  slow or dead worker does not slow `/v1`, `/v1/relay`, `/v1/epub` or `/load`.
- **R5.4 Health.** When enabled, `/ready` has `recognition` with the backend, its
  state (`available`, `unavailable`), active, queued and limits. A probe takes at
  most 1 second and is reused for 10. An unavailable backend does not make the
  service unready.
- **R5.5 Privacy.** No image, label, score, typed text, address or cookie in logs,
  errors or `/ready`. Nothing is written to disk.

### Challenges: report and human assistance

- **R6.1 Report.** With `CHALLENGE_REPORT=true`, a `/v1` browser answer carries
  `challenge` when a check was still on the page: `{"kind", "state"}`, `state` being
  `unresolved` (known check, not passed) or `unsupported` (an interactive widget the
  service does not handle). A 408 for an unresolved check carries it beside `detail`.
  Status codes do not change. Without the setting nothing changes.
- **R6.2 Assist.** With `ASSIST_ENABLED=true`, a `/v1` browser request may set
  `"assist": true`. When a check appears, the request keeps its browser and a person
  operates the page at `/assist/{requestId}`: a current picture, clicks, text, keys,
  and "Done" for a widget whose end the service cannot see. The service's own
  attempts pause meanwhile. The request then continues as after any solved check.
- **R6.3 Truth.** "Done" does not make it a success: the page is inspected again, and
  a check that is still there is reported as R6.1 says.
- **R6.4 Bounds.** The view exists only while that request holds the browser at a
  check, and at most until `maxTimeout`, which is limited to 600 s for assist. Then
  every `/assist` address answers 404. One request at a time, by the existing browser
  FIFO; the documentation says that others wait.
- **R6.5 Access.** The request ID is the key, so assist needs a caller-supplied
  random UUID. Input needs a JSON content type and a same-origin or absent `Origin`.
  Answers are `no-store`, the page cannot be framed and loads nothing external.
- **R6.6** `assist` with scripts, with the `http` or `auto` transport, or while
  disabled is refused with 422. The rules for a challenged POST do not change.

### Tests and documentation

- **R7.1** Offline tests with synthetic images and local fixture pages show:
  recognition, unavailable backend, uncertain output, deadline, cancellation while
  queued and while running, and clean shutdown. No public website.
- **R7.2** With everything off, the OpenAPI document and `/ready` equal the previous
  release's, and the existing suites pass unchanged.
- **R7.3** Documentation for callers and operators, and benchmarks: latency per task,
  worker memory and CPU, and the effect on a parallel browser request, measured
  under the production limits.

## Where it applies

| Way in | Applies | Reason |
|---|---|---|
| `/v1/recognize` | R2 to R5 | the new endpoint |
| `/v1` browser requests, GET and POST | R6 | the caller owns the one page |
| `/v1` with scripts | report only | the caller's script operates the page; two operators would conflict |
| `/v1` with `http` or `auto` | no | no page of its own to look at; `auto` returns the interstitial or uses the browser without assist |
| `/v1/relay` | R1.2 checked, not R6 | one solve is shared by several callers, so no single one can own its view |
| `/v1/epub` | R1.2 checked, not R6 | native download without a browser page |
| `/load` | not R6 | Open WebUI's fixed contract has no field for it |
| `/health`, `/usage`, `/queue` | unchanged | assisted time counts as browser time as before |
