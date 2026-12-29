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

- **R1.1 Shutdown.** On SIGTERM the service takes no new work and answers requests
  that still wait in a queue with 503 at once; none of them gets a browser any more.
  Running requests have 90 seconds, longer than an ordinary request can take, and are
  then cancelled. Cleanup has 45 seconds; at 150 seconds the process ends itself, which
  ends every browser in the container. Compose allows 165. An idle service ends
  within 2 seconds. This replaces the two 60-second close guards during shutdown only.
- **R1.1a Release path.** The swap and its rollback carry the stop period into the
  Compose file that really runs, give the service at least its own 150 seconds
  to stop, and count recognition work, when enabled, before they call it idle.
- **R1.2 Redirects** ([#53](https://github.com/Darkaxt/Byparr/issues/53)). A redirect
  to a visited URL after the cookies changed is not a loop. Loops still end after a
  fixed number of such returns.
- **R1.3 Caller gone.** A browser request without scripts is cancelled when its caller
  disconnects, from the queue through browser start, page work and teardown, as
  scripted requests already are. One task owns the receive events all the time. The next
  request gets the browser only after teardown.

### Recognition contract

- **R2.1 Endpoint.** `POST /v1/recognize` exists only when a backend is configured.
  Otherwise the route, the OpenAPI document and `/ready` are exactly as before.
- **R2.2 Classification.** `{"task":"classify","image":B64,"labels":[…]}` with 2 to 32
  distinct labels of at most 100 characters.
- **R2.3 Similarity.** `{"task":"similarity","image":B64,"candidates":[B64,…]}` with 1
  to 16 candidates.
- **R2.4 Limits and order.** Checked in this order: timeout header, admission, body size,
  JSON and fields, base64, image sizes, signature, supported task, decoding by the
  backend. PNG, JPEG or WebP, at most 2 MiB per image and 4 MiB together, decoded from
  base64. Unknown fields are refused.
- **R2.5 Outcome.** The answer has `outcome`, the backend's name and model, and
  `elapsedMs`. Its payload depends on the outcome:

  | `outcome` | `scores` | `matches` | `reason` |
  |---|---|---|---|
  | `recognized` | one per label or candidate, request order, 0 to 1 | accepted indexes, at least one | absent |
  | `uncertain` | the same | empty | `low_score` or `small_margin` |
  | `unsupported` | `null` | empty | `task` or `format` |
- **R2.6 Uncertainty is decided in one place**, for every backend. `minScore`
  (default 0.6) and, for classification, `minMargin` over the second label (default
  0.1) must both be met. A similarity request matches every candidate that reaches
  `minScore`; none is `uncertain`.
- **R2.7 Failures are not outcomes.** 413 too large, 422 invalid request or an image
  the backend cannot decode, 408 deadline, 499 caller gone, 502 backend answered nonsense (wrong count, not
  finite, out of range), 503 queue full or backend unavailable.

### Backends

- **R3.1 Interface.** A backend has a name, the tasks it supports, `recognize`,
  `probe` and `close`. The endpoint knows no concrete backend. Adding one touches
  its own module and the configuration choice only.
- **R3.2 Mock.** Deterministic and in-process: scores come from a table keyed by the
  images' SHA-256. It never decodes: bytes with a valid signature that are not in the
  table score 0 everywhere, so they are `uncertain`. Table entries can also say
  unreadable, unsupported, slow, unavailable or malformed, for tests.
- **R3.3 Worker client.** Talks to a separate process over a Unix socket. One
  connection per job. To cancel, the client closes only its sending side and goes on
  reading; the worker closes the connection when the job has really ended. The caller
  gets its 408 at the deadline without waiting for that: a separate cleanup keeps the
  slot until the worker has closed, for at most 5 seconds. If it has not by then, the
  connection is dropped and the backend is `unavailable` until a new probe answers `ok`;
  a cached probe does not count.
- **R3.4 No new dependency in the core image**: no inference runtime, image
  library or model. No external inference service is needed or contacted.

### Worker

- **R4.1 Isolation.** Its own image and container: no network, read-only file
  system, no capabilities, no privilege gain, non-root, own CPU, memory and process
  limits. Models are mounted read-only.
- **R4.2 Engine.** The worker's engine is replaceable too. One real CPU engine is
  delivered: an ONNX image-text embedding model for both tasks. Its files are
  pinned by revision and SHA-256 and checked at start; a mismatch stops the worker.
- **R4.3 Untrusted images.** Dimensions are checked before pixels are decoded: at
  most 4096 per side and 16 megapixels, one frame only. Images are decoded one after
  another and reduced to the model's input size at once, so never more than one
  full-size picture is in memory. An unreadable image is an error of the request,
  never a crash. The largest allowed request stays under 80 % of the worker's memory
  limit, which is 1 GiB unless the benchmark shows that less is enough.
- **R4.4 Supervision.** The worker's main process owns the socket and never runs
  inference; the engine is a child process with one job at a time. On cancellation or
  deadline the child has 2 seconds to stop, then it is killed and replaced. The worker
  answers `busy` until the old job has really ended and `starting` until the new child
  is ready. A child that dies by itself is handled the same way, with a growing pause
  between restarts.
- **R4.5 Bounded input.** At most 4 connections. A complete frame, not only its first bytes, must arrive
  within 2 seconds and all images within 5, or the connection is closed; lengths are
  validated before memory is reserved. The end of the client's sending side during a
  job cancels it. A
  probe is answered while a job runs. A stale socket file is replaced at start.

### Resources and health

- **R5.1 Admission.** One job runs and `RECOGNITION_QUEUE` wait (default 4, at most
  16); more get 503. Admission comes before the framework reads or parses the body, so
  refused requests cost no image memory. Every way out frees the slot.
- **R5.2 Deadline.** The request header `X-Timeout-Ms` (1000 to 60000, default 10000)
  is known before the body. One monotonic clock from arrival covers queue, upload,
  parsing, connecting, sending, the job and its answer. One task owns the receive
  events: it reads the body and then watches for the disconnect. A caller that leaves
  before its body was read is noticed at its admission at the latest.
- **R5.3 Independence.** Recognition never takes or waits for a browser lease. Measured
  under the production limits against recognition off: with a worker that is busy all
  the time, a browser request on a local page takes at most 15 % longer (median) and
  `/v1/epub` and `/load` on local pages at most 15 % longer as well, and `/ready`, `/v1`
  over HTTP and `/v1/relay` stay under 100 ms at the 95th percentile on local fixtures; with an unavailable worker the difference is within 5 %. No restart
  and no slot left taken afterwards.
- **R5.4 Health.** When enabled, `/ready` has `recognition` with the backend, its
  state (`ready`, `busy`, `starting`, `unavailable`), active, queued and the limit. A probe takes at
  most 1 second and is reused for 10. An unavailable backend does not make the
  service unready.
- **R5.5 Privacy.** No image, label, score, typed text, key, address or cookie in logs,
  errors or `/ready`. Nothing is written to disk.

### Challenges: report and human assistance

- **R6.1 Report.** With `CHALLENGE_REPORT=true`, or for a request that uses assist, an
  answer produced by the browser carries `challenge` when a check was still on the page:
  `{"kind", "state"}`, `state` being `unresolved` (known check, not passed) or
  `unsupported` (an interactive widget the service does not handle). Status codes do
  not change:

  | Today's answer | With a check still there |
  |---|---|
  | 200 with the page | the same, with `challenge` |
  | 408 or 502 for an unresolved check | the same, `challenge` beside `detail` |
  | 409 for a challenged POST | unchanged |

  This includes `auto` when it used the browser, and scripted requests. An answer of the
  HTTP transport never has it. Without the setting and without assist nothing changes.
- **R6.2 Assist.** With `ASSIST_ORIGIN` set, a `/v1` browser request may carry
  `assistKey`, a random value of at least 128 bits chosen by the caller. When a check
  appears, the request keeps its browser and a person operates the page at `/assist`: a
  current picture, clicks, text, keys, and "Done" for a widget whose end the service
  cannot see. The service's own attempts pause meanwhile. The request then continues as
  after any solved check.
- **R6.3 Truth.** "Done" does not make it a success: the page is inspected again, and
  a check that is still there is reported as R6.1 says.
- **R6.4 Bounds.** The session exists only while that request holds the browser at a
  check, at most until `maxTimeout`, which is limited to 600 s for assist. It ends
  first, with its running picture and input operations, before the browser is closed
  or handed on. One picture is taken at a time, at most two a second and 2 MiB each;
  8 inputs may wait, a text has at most 200 characters. The browser FIFO still allows one
  owner; the documentation says that others wait.
- **R6.5 Access.** The request ID is not a secret and gives no access.
  - Every read and input needs the request's `assistKey` in the header `X-Assist-Key`,
    compared in constant time. The service keeps only its hash, for that session; a later
    request with the same ID needs its own key.
  - `/assist` itself is a fixed page without data. The link carries ID and key behind
    `#`, which browsers do not send; the page removes them from the address bar.
  - `ASSIST_ORIGIN` is the one address the view is used at: `https`, or `http` for a
    loopback address. Every request that carries a key, the `/v1` request that brings it
    included, must come over that transport: its `Host`, and `Origin` when present, match
    the address, and for `https` the proxy in front says `X-Forwarded-Proto: https`; for a
    loopback address the peer is loopback itself. Anything else is refused, a `/v1`
    request with 422 before a browser starts. The documentation says that the proxy must
    set this header itself and be the only way in from other machines.
  - Missing, wrong and expired keys and unknown IDs get the same 404.
  - Answers are `no-store`, the page cannot be framed and loads nothing external, and
    input needs a JSON content type.
- **R6.6** `assistKey` with scripts, with the `http` or `auto` transport, or while
  assist is off is refused with 422. The rules for a challenged POST do not change.

### Tests and documentation

- **R7.1** Offline tests with synthetic images and local fixture pages show:
  recognition, unavailable backend, uncertain output, deadline, cancellation while
  queued and while running, and clean shutdown. No public website.
- **R7.2** With everything off, the OpenAPI document equals the previous release's
  apart from the version, an idle `/ready` has the same fields and values apart from the
  version, and the existing suites pass unchanged.
- **R7.3** Documentation for callers and operators, and benchmarks: latency per task,
  worker memory and CPU, and the effect on a parallel browser request, measured
  under the production limits.

## Where it applies

| Way in | Applies | Reason |
|---|---|---|
| `/v1/recognize` | R2 to R5 | the new endpoint |
| `/v1` browser requests, GET and POST | R1.3, R6 | the caller owns the one page |
| `/v1` with scripts | R6.1 only | the caller's script operates the page; two operators would conflict |
| `/v1` with `auto` | R6.1 when the browser answered | a person cannot know beforehand whether there will be a page to operate |
| `/v1` with `http` | R1.2 | no page |
| `/v1/relay` | R1.2 checked, not R6 | one solve is shared by several callers, so no single one can own its view |
| `/v1/epub` | R1.2 checked, not R6 | native download without a browser page |
| `/load` | not R6; disconnects are already handled | Open WebUI's fixed contract has no field for it |
| release swap and rollback | R1.1a | they stop the service and decide when it is idle |
| `/health`, `/usage`, `/queue` | unchanged | assisted time counts as browser time as before |
