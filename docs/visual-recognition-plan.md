# Plan: visual recognition and assisted challenges

Implements [the specification](visual-recognition-spec.md). Status is in the stage
issues of the milestone "Visual recognition". Stages run in order; each ends with
its own tests. One audit and one release at the end, with everything off.

## Stage 1: hardening (R1.1, R1.1a, R1.2, R1.3)

- Shutdown and disconnects: `main.py`, `src/admission.py`, `src/utils.py`,
  `src/endpoints.py`, the Compose files, `tools/release/swap.py`.
- Redirects: `src/http_policy.py`, `src/http_transport.py`; check `src/relay.py` and
  `src/epub.py`.
- Evidence: each regression test fails on the previous release. In the real image and
  through its entry point: SIGTERM while idle, with one browser request running and one
  queued, and with a request that ignores its cancellation; a caller leaving during
  browser start and during page work with a successor waiting. The swap and rollback
  tests check the stop period in the resulting Compose file.

## Stage 2: contract, backends, endpoint (R2, R3, R4.4, R4.5, R5, part of R7)

- `src/recognition/contracts.py`: request and answer models, `decide()` (R2.6).
- `src/recognition/backends.py`: the `Backend` protocol, `BackendUnavailable`,
  `BackendInvalid`, the factory. `mock.py` and `worker_client.py` beside it.
- `src/recognition/service.py`: admission, body, deadline, cancellation, probe,
  close. `src/recognition/api.py`: the router, included by `main.py` only when enabled.
- `recognition_worker/`: `protocol.py`, `server.py` (socket, supervisor), `child.py`
  (the engine process) and `engines/fixture.py`, which can also ignore cancellation and
  crash. Nothing here is imported by `src`; `protocol.py` is copied into
  neither, but both sides are tested against the same recorded frames.

**Interface between core and worker, version 1.** A frame is a 4-byte big-endian
length and that many bytes of UTF-8 JSON, at most 64 KiB. Request:
`{"v":1,"op":"recognize","task","labels","images":[byte lengths],"deadlineMs"}`,
followed by the raw images in that order (for similarity the query first), or
`{"v":1,"op":"probe"}`. `deadlineMs` is a duration: what is left of the caller's time when
the frame is sent, counted by the worker from the frame's arrival. The client enforces its
own clock as well, sending included. Answer: one frame,
`{"v":1,"status":"ok|unsupported|bad_image|busy|starting|failed","name","model","tasks","scores"}`;
a probe is answered with `ok`, `busy` or `starting`, and `busy` or `starting` for a job
becomes 503. The client's half-close means cancel; the worker's close means that the
job has ended.
Another version is answered with `failed`. The client closing the connection
cancels.

**Engine interface:** `name`, `model`, `tasks`,
`scores(task, images, labels, cancelled) -> list[float]`, where `cancelled` is a
`threading.Event`.

- Evidence: R7.1 for the endpoint on both backends, on TCP loopback and, in the
  container, on the Unix socket; OpenAPI and `/ready` as R7.2 says when off. Every row of
  R2.5, thresholds at their exact value, malformed scores and unreadable images. A short
  deadline while queued and in mid-upload, and a caller leaving at each step. With an
  engine that ignores cancellation: caller gone, deadline, restart between probe and
  job, a job right after, a worker that closes late or never, and a partial frame; a
  408 is on time, and 499 and 503 stay distinct from it; the old process has ended before the next job starts.

## Stage 3: real engine and worker image (R4.1 to R4.3, benchmarks of R7.3)

- `recognition_worker/engines/onnx_embedding.py`, its own `pyproject.toml` and lock,
  `Dockerfile.recognition`, `compose.recognition.yaml` (an overlay), and a tool that
  fetches the pinned model files and verifies them.
- Evidence: synthetic shapes and colours classified and compared; hostile images
  refused; worker without network; the kill of R4.4 repeated under the worker's real
  limits. The memory of the largest allowed request is measured before the model is
  settled. Benchmark table against the tolerances of R5.3.

## Stage 4: challenge report and assist (R6, part of R7)

- `src/challenge.py`: describe the check that is on the page. `src/assist.py`: session,
  routes and page. `src/models.py`, `src/endpoints.py`: `assist` and `challenge`.
- Evidence: local fixture pages in the real browser: passed by hand, "Done" while the
  check is still there, deadline, caller gone during start and work with a second request
  waiting, no operation left when the browser is handed on. Denied reads and inputs:
  missing, wrong and stale key, reused ID, other `Host` or `Origin`, and a key sent to
  `/v1` over cleartext from another machine; the logs of all this
  hold no key and no text. Report and assist settings in every combination, for 200, 408,
  409 and 502, with `browser`, `auto` and scripts.

## Stage 5: delivery (R5.3, R7.2, R7.3)

- One mixed SIGTERM test: an assisted browser request, a second one queued, a running
  recognition and an HTTP request; nothing is left and nothing queued starts.
- Documentation, release scripts extended by the new files and fixtures, comparison
  of every requirement, audit, release with everything off, production checks.

## Rejected

- **Inference inside the service:** 1 CPU and 2 GiB are shared with Firefox, and the
  image would carry a runtime most installations never use.
- **HTTP to the worker:** needs a network the worker should not have.
- **Feeding results into the challenge handling:** that is the automation the issue
  excludes.
- **VNC for assistance:** a display server and another port for what a picture and
  a few input events do.

## Review focus

1. A worker that accepts the connection and never answers: 408 in time, slot free.
2. The worker restarts between probe and job: 503, never a hang.
3. The caller disconnects while queued, or while a person is using the assist view.
4. A tiny file that declares enormous dimensions.
5. SIGTERM while a recognition, an assist view and a browser request are active.
