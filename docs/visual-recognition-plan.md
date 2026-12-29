# Plan: visual recognition and assisted challenges

Implements [the specification](visual-recognition-spec.md). Status is in the stage
issues of the milestone "Visual recognition". Stages run in order; each ends with
its own tests. One audit and one release at the end, with everything off.

## Stage 1: hardening (R1.1, R1.2)

- Shutdown: `main.py`, both Compose files, a container test that sends SIGTERM with a
  browser request running.
- Redirects: `src/http_policy.py`, `src/http_transport.py`; check `src/relay.py` and
  `src/epub.py`.
- Evidence: each regression test fails on the previous release.

## Stage 2: contract, backends, endpoint (R2, R3, R4.4, R5, part of R7)

- `src/recognition/contracts.py`: request and answer models, `decide()` (R2.6).
- `src/recognition/backends.py`: the `Backend` protocol, `BackendUnavailable`,
  `BackendInvalid`, the factory. `mock.py` and `worker_client.py` beside it.
- `src/recognition/service.py`: admission, body, deadline, cancellation, probe,
  close. `src/recognition/api.py`: the router, included by `main.py` only when enabled.
- `recognition_worker/`: `protocol.py`, `server.py` (one job, cancel, overrun exit) and
  `engines/fixture.py`. Nothing here is imported by `src`; `protocol.py` is copied into
  neither, but both sides are tested against the same recorded frames.

**Interface between core and worker, version 1.** A frame is a 4-byte big-endian
length and that many bytes of UTF-8 JSON, at most 64 KiB. Request:
`{"v":1,"op":"recognize","task","labels","images":[byte lengths],"deadlineMs"}`,
followed by the raw images in that order (for similarity the query first), or
`{"v":1,"op":"probe"}`. Answer: one frame,
`{"v":1,"status":"ok|unsupported|bad_image|busy|failed","name","model","tasks","scores"}`.
Another version is answered with `failed`. The client closing the connection
cancels.

**Engine interface:** `name`, `model`, `tasks`,
`scores(task, images, labels, cancelled) -> list[float]`, where `cancelled` is a
`threading.Event`.

- Evidence: R7.1 for the endpoint on both backends, on TCP loopback and, in the
  container, on the Unix socket; OpenAPI and `/ready` unchanged when off.

## Stage 3: real engine and worker image (R4.1 to R4.3, benchmarks of R7.3)

- `recognition_worker/engines/onnx_embedding.py`, its own `pyproject.toml` and lock,
  `Dockerfile.recognition`, `compose.recognition.yaml` (an overlay), and a tool that
  fetches the pinned model files and verifies them.
- Evidence: synthetic shapes and colours classified and compared; hostile images
  refused; worker without network; benchmark table on the server under the
  production limits.

## Stage 4: challenge report and assist (R6, part of R7)

- `src/challenge.py`: describe the check that is on the page. `src/assist.py`: session,
  routes and page. `src/models.py`, `src/endpoints.py`: `assist` and `challenge`.
- Evidence: local fixture pages in the real browser: passed by hand, "Done" while the
  check is still there, deadline, caller gone, second request waiting, foreign
  `Origin`, unknown ID.

## Stage 5: delivery (R5.3, R7.2, R7.3)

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
