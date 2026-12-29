# Optional HTTP transport

Existing clients remain on the same browser-backed `/v1` path. Transport is
a per-request choice, not a global switch. This preserves the FlareSolverr-shaped
response, existing POST and scripting semantics, and the browser FIFO.

| Transport | Ordinary GET | Explicit POST | Scripts / preflight / replay |
|---|---|---|---|
| Omitted or `browser` | Browser | Browser | Browser |
| `http` | Isolated HTTP | Isolated HTTP | 422 (not supported) |
| `auto` | HTTP first, browser only on a recognized interstitial | Browser only | Browser only |

Examples (replace the fixture URL with a target you are authorized to request):

```json
{"cmd":"request.get","url":"https://example.test/","maxTimeout":60000}
```

```json
{"cmd":"request.get","url":"https://example.test/","transport":"auto","maxTimeout":60000}
```

```json
{"cmd":"request.post","url":"https://example.test/submit","transport":"http","postData":"a=b","headers":{"Content-Type":"application/x-www-form-urlencoded"}}
```

HTTP returns the actual target status in `solution.status`, the final URL,
response headers, scoped cookies, and supported text/JSON/PDF content. A target
403 or 429 is returned without trying another transport. Network uncertainty,
invalid redirects, unsupported binary responses, and policy or capacity errors
also do not trigger fallback. Auto considers only a specifically recognized
browser-required interstitial and never repeats a POST between transports.
HTTP mode returns the interstitial response itself, without launching Firefox.

An HTTP operation creates and closes its own native session and uses its
truthful `Byparr-HTTP/1.0` user agent. The browser manages its own user agent
and cookies; clearance is not transplanted across the two identities. Neither
mode is a generic CAPTCHA solver. The existing per-request proxy headers
(`X-Proxy-Server`, `X-Proxy-Username`, `X-Proxy-Password`) override the complete
configured proxy identity. HTTP does not inherit ambient proxy variables.

## Limits of every request

- A request body over 8 MiB is refused with 413 while an endpoint reads
  it, before parsing.
- A 422 names the field and the problem, never the value.
- A browser request without scripts ends 30 seconds after `maxTimeout` at the
  latest (408), also when the page's own script never yields. Queue time is extra.
- A page that shows "checking your browser" and reloads by itself gets up to 20
  seconds for that, within `maxTimeout`. If the notice stays or the
  reload brings no document, the answer is 502.
  When a POST met such a page and it went away, the answer is a 409 as after any
  challenge, unless `replayPostOnChallenge` permits one repeat.
- A PDF is returned only with a PDF signature, otherwise the answer is a 502. The
  browser fetches a shown PDF again for its bytes; another status than the page
  had or more than 64 MiB is a 502 too.
- If a page context or the browser takes over a minute to close, the service ends itself and
  relies on the container's restart policy; two browsers never run side by side.

## Relay: pages and images through a solved clearance

`POST /v1/relay` lets a client on another network read a challenged site,
images included. `/v1` cannot do that: a clearance cookie is only valid from the
address that solved it. The relay therefore solves once in the browser, keeps
the `cf_clearance` cookie and user agent in memory, and fetches everything with
a native client that has Firefox's TLS and HTTP/2 fingerprint.

```json
{"url":"https://example.test/page/1.webp","headers":{"Referer":"https://example.test/"},"maxTimeout":60000}
```

| Field | Meaning |
|---|---|
| `url` | Absolute http(s) URL on a public host |
| `method` | `GET` (default), `HEAD` or `POST` |
| `headers` | At most 64 and 16 KiB. The solver's own `User-Agent`, `Host`, `Content-Length`, `Connection`, `Accept-Encoding` and other connection headers win. `Cookie` is merged under the clearance and stays on exactly this host across redirects |
| `body` | Base64, POST only, at most 1 MiB decoded |
| `maxTimeout` | 1000 to 180000 milliseconds for the queue, the solve and reading the whole upstream body |

Success is always HTTP 200 with the exact decoded bytes. The target's answer is
in `X-Relay-Status`, `X-Relay-Url` (after redirects) and `X-Relay-Headers`,
base64 of a JSON array of `[name, value]` pairs without the clearance cookie and
transfer headers. The outer `Content-Type` is always `application/octet-stream`.
Any other status is a relay failure with `detail`: 408 not solved or not
answered in time, 413 over 64 MiB, 422 invalid request or non-public target, 502
unreachable target or refused redirect, 503 queue full, too
many requests waiting for a solve, or a proxy is configured. A response that fails
midway is cut off, never ended as if it were complete.

- One browser solve per site, shared by simultaneous requests, only when the
  target answers `cf-mitigated: challenge`. It uses the ordinary browser FIFO
  and stops when nobody waits for it. Other relay requests never use the browser.
- A challenged request was not processed, so only that hop is sent again, a POST
  at most once. A form
  that already redirected is not resubmitted.
- Every hop is resolved once, refused if any address is private, loopback,
  link-local, shared (100.64.0.0/10) or multicast, and connected to the checked
  address. The redirect rules below apply; across origins `Referer` is reduced
  to its origin and other caller headers are dropped.
- A clearance goes only to the hosts the site issued it for: its exact host, or
  the whole domain when the cookie says so.
- Eight active fetches and 64 waiting, shown as `relay` in `/ready`. Requests
  waiting for a browser solve hold no fetch slot; at most 64 may wait, shown as
  `solving`, and more are refused with 503. A
  client that stops reading is not covered by `maxTimeout`: it is cut off 120
  seconds after its response started.
- Clearances are for at most 64 sites and disappear on restart. Nothing is
  written to disk; URLs, cookies and bodies are not logged. `X-Proxy-*` headers
  are refused, because a clearance belongs to the configured exit address. With
  a configured proxy the relay answers 503: the proxy would resolve names itself,
  so the public-address check could not hold.

## Execution and monitoring

- Redirects are explicit HTTP redirects. Cycle detection and the total deadline
  end loops; there is no fixed redirect hop count. A redirect back to a visited
  URL is allowed when the cookies that would be sent to it changed since the
  previous visit, up to three such returns per URL. HTTPS downgrades and
  malformed or credential-bearing URLs are rejected. Sensitive headers are
  removed on cross-origin transitions. HTTP-only cross-origin POST preservation
  is refused; the existing browser path is unchanged.
- The HTTP body limit is 8 MiB decoded data. Ordinary supported responses are
  text, JSON and PDF. This is not a general binary download API.
- HTTP has four active slots and 16 waiting slots. This is independent of the
  existing single-browser FIFO. The total deadline includes the HTTP queue,
  redirect chain and, for eligible auto operations, subsequent browser queue,
  launch, execution and cleanup. The browser-only queue timing is unchanged.
- `/ready` remains browser-free and includes a new `http` object with
  `active`, `queued`, `limit` and `queueLimit`. Existing `browser` fields
  are unchanged. `/health` retains its existing browser health probe;
  `/load` and `/v1/epub` are unchanged in transport selection.
- `/usage` counts browser requests by site since the start, in memory only:
  requests, failures, seconds holding the browser (without the queue) and
  observed Cloudflare challenges. `cleared` counts plain GETs answered with a
  clearance; `repeats` and `repeat_seconds` estimate what one clearance reused
  for 30 minutes would have saved. At most 200 sites are listed; older ones are
  summed under `unlisted`. It shows site names to the service's callers, never
  paths or queries.
- `/queue/{requestId}` keeps the previous live position/total/state fields.
  HTTP tickets additionally report `transport: "http"`. While auto changes
  admissions, a brief handoff can have no queue ticket (404); the request ID
  stays reserved. Polling is safe; do not resubmit. Canonical request IDs are
  unique across active `/v1` and `/v1/epub` operations (409 on duplicates).
- Cleanup happens before a successful transport response; disconnected HTTP
  operations and active auto fallback are cancelled. Queued browser operations
  keep the existing disconnect handling.

## Locked packaging and qualification

Python 3.14 remains pinned. curl-cffi 0.17.1 and its dependencies are resolved
in `uv.lock`; the immutable custom image base is unchanged. See
[offline overlay staging](custom-post.md#optional-http-engine-dependency-overlay)
for amd64 and arm64 selection and SHA-256 verification. Stage only into a clean,
disposable context. Neither creating the source checkout nor running the unit
suite promotes a production image.

Selected offline suite, including existing POST/scripting, queue, EPUB,
GeoIP, maintenance, response-integrity, and new real curl-cffi loopback and
ASGI API tests:

```bash
uv sync --locked --group test
uv run pytest -q tests -k 'not test_bypass and not test_json_api and not test_health_check and not test_pdf_handling and not test_owui_load_basic and not test_owui_load_multiple_urls and not test_owui_load_invalid_url_graceful and not test_owui_load_accepts_valid_key'
```

The excluded tests use actual external targets or browser startup. The
GeoIP fixture is the committed synthetic test database; run the reviewed
runtime GeoIP patch against the disposable environment first.

The following results were obtained on Python 3.14.11, FastAPI 0.142.1,
curl-cffi 0.17.1, with all selected tests passing (126 tests, 19 subtests
before the relay,
13 external cases deselected). The four amd64 overlay wheels were verified
against the lock; arm64 wheel selection was checked against the lock.

## Reproducible benchmark

The benchmark uses a local JSON fixture and in-process ASGI requests. Run each
mode in a fresh process. For HTTP and auto it explicitly forbids any browser
launch:

```bash
uv run python tools/benchmark_transports.py --mode http
uv run python tools/benchmark_transports.py --mode auto
```

A single run on 2026-12-27 in the custom image (`--network=none`, one CPU, 2 GiB,
low CPU priority on a busy four-core host): first request, three sequential warm
requests and four simultaneous ones per mode.

| Mode | First request | Warm median | Four concurrent, wall time | Added process-tree RSS | Browser launches |
|---|---:|---:|---:|---:|---:|
| browser | 5094.5 ms | 4944.6 ms | 20504.3 ms | 1110-1157 MiB | 8 / 8 |
| http | 96.0 ms | 4.3 ms | 10.5 ms | 5.8 MiB | 0 / 8 |
| auto | 106.0 ms | 2.8 ms | 10.4 ms | 5.6 MiB | 0 / 8 |

RSS is a sampled sum of resident pages across the process tree and can count
shared pages twice. These are small-sample observations of a trivial local JSON
response, not limits or a promise for real sites. The browser serializes
requests by design, hence its concurrent figure.

## Installed-browser qualification

Run in the built custom image with the repository's `tools` and `tests` mounted
read-only and `--network=none`; the runner refuses any other active interface:

```bash
python tools/offline_browser.py --binary "$BINARY" transport_modes_integration
python tools/offline_browser.py --binary "$BINARY" browser_integration
python tools/offline_browser.py --binary "$BINARY" redirect_integration
python tools/offline_browser.py --binary "$BINARY" script_integration
python tools/offline_browser.py --binary "$BINARY" challenge_classification_integration
python tools/offline_browser.py --binary "$BINARY" javascript_interstitial_integration
python tools/benchmark_transports.py --mode browser --binary "$BINARY"
```

`BINARY` is the bundled, patched Firefox. All six passed on 2026-12-27 (58 real
browser launches). The fixtures are independent and may run in parallel
containers; run the benchmark alone.

The relay was also checked live from the server's own address. After one solve
(about 22 to 26 s), pages and images from challenged sites took well under a
second each, and 30 images of one chapter took 0.7 s together. Sites change:
this is evidence for that day, not a guarantee.
