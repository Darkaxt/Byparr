# Recognition, check reports and help from a person

Three optional parts. **All of them are off by default**, and with all of them off
the service behaves as it did before they existed.

| Part | What it does | Switched on by |
|---|---|---|
| [Recognition](#recognition) | Compares a picture you send with labels or with other pictures | `RECOGNITION_BACKEND` |
| [Check report](#check-report) | Says in an answer that a check was still on the page | `CHALLENGE_REPORT` |
| [Assist](#assist) | Lets a person operate a page that is held at a check | `ASSIST_ORIGIN` |

A "check" is a page or a widget that wants to know whether a person is there.

Recognition has no connection to the other two. It only sees pictures that a caller
sends, and the service never clicks, types or decides anything on a page because of a
recognition result.

The requirements behind this page are in the
[specification](visual-recognition-spec.md).

## For callers

### Recognition

`POST /v1/recognize` exists only when the operator switched it on; otherwise it is a
404. It opens no page and does not wait for the browser.

**Which label fits the picture?** Send 2 to 32 different labels of 1 to 100 characters:

```json
{
  "task": "classify",
  "image": "BASE64",
  "labels": ["a red circle", "a blue square"],
  "minScore": 0.6,
  "minMargin": 0.1
}
```

```json
{
  "outcome": "recognized",
  "backend": "onnx",
  "model": "clip-vit-base-patch32-int8",
  "elapsedMs": 120,
  "scores": [0.97, 0.03],
  "matches": [0]
}
```

**Which pictures look like this one?** Send 1 to 16 candidates:

```json
{
  "task": "similarity",
  "image": "BASE64",
  "candidates": ["BASE64", "BASE64"],
  "minScore": 0.6
}
```

```json
{
  "outcome": "uncertain",
  "backend": "onnx",
  "model": "clip-vit-base-patch32-int8",
  "elapsedMs": 180,
  "scores": [0.41, 0.22],
  "matches": [],
  "reason": "low_score"
}
```

The numbers in these answers are examples. With curl:

```bash
printf '{"task":"classify","image":"%s","labels":["a red circle","a blue square"]}' \
  "$(base64 < picture.png | tr -d '\n')" |
  curl -sS http://127.0.0.1:8191/v1/recognize \
    -H 'Content-Type: application/json' -H 'X-Timeout-Ms: 15000' --data-binary @-
```

`scores` has one value from 0 to 1 per label or candidate, in the order you sent them.
`matches` lists the positions that were accepted, counted from 0. Look at `outcome`
first:

| `outcome` | Meaning | `reason` |
|---|---|---|
| `recognized` | One label, or at least one candidate, was accepted | absent |
| `uncertain` | Nothing was accepted; `scores` still shows how close it was | `low_score`: nothing reached `minScore`. `small_margin`: the best label is too close to the second one |
| `unsupported` | The request could not be judged; `scores` is `null` | `format`: not a PNG, JPEG or WebP. `task`: this backend does not do the task |

`minScore` (default 0.6) and `minMargin` (default 0.1, only for `classify`) go from 0
to 1. Do not treat `uncertain` as a weak yes: ask a person, or send a better picture.

**Limits.** PNG, JPEG or WebP, one frame, given as plain base64 without a `data:`
prefix. At most 2 MiB per picture and 4 MiB together before base64, and 6 MiB for the
whole request. The delivered worker refuses pictures with more than 4096 pixels on a
side or 16 million in all. Unknown fields are refused.

**Time.** The header `X-Timeout-Ms` takes 1000 to 60000; the default is 10000. It
covers everything from the arrival of the request on, waiting included. One picture job
runs at a time and a few others wait for it.

**Cancelling.** Close the connection. The job is stopped, also while it waits.

| Status | Meaning |
|---|---|
| 200 | Judged; read `outcome` |
| 408 | Not finished within `X-Timeout-Ms` |
| 413 | A picture, all pictures together or the request is too large |
| 422 | Invalid header, JSON or field, or a picture that cannot be decoded |
| 499 | The caller went away; it only shows in the log |
| 502 | The backend gave an answer that makes no sense |
| 503 | Too many requests wait, the backend cannot be reached or is starting, or the service is stopping. Try again later |

### Check report

With `CHALLENGE_REPORT=true`, an answer from the browser says so when a check was still
on the page. A request with an `assistKey` gets this without the setting. Status codes
stay as they are:

| Answer | With a check still on the page |
|---|---|
| 200 with the page | the same, with `challenge` |
| 408 or 502 because of the check | the same, with `challenge` beside `detail` |
| 409 for a POST that met a check | unchanged, without `challenge` |

```json
{
  "detail": "The check is still on the page",
  "challenge": {"kind": "interstitial", "state": "unresolved"}
}
```

| `kind` | What is on the page | `state` |
|---|---|---|
| `interstitial` | A page that stands in front of the real one | `unresolved` |
| `verification_page` | A page with a control to confirm | `unresolved` |
| `cookie_redirect` | A page that sets a cookie and loads again | `unresolved` |
| `browser_notice` | A page saying that your browser is being checked | `unresolved` |
| `checkbox_widget` | A box to tick inside an ordinary page | `unsupported` |
| `puzzle_widget` | A picture puzzle inside an ordinary page | `unsupported` |

`unresolved` means that the service knows this check but it was not passed.
`unsupported` means that the service does not handle it. So a 200 can still carry a
page whose form waits for a widget, and after a script of your own, a 200 can also carry
an `unresolved` check. No `challenge` in a 200, 408 or 502 means that the service knew of
no check at the end, not that there is none.

Requests with scripts and `"transport": "auto"` report too, when the browser gave the
answer. Answers of the HTTP transport never have the field, nor do `/load`,
`/v1/relay` and `/v1/epub`.

### Assist

Send `assistKey` with a `/v1` request, and the request is handed to a person when its
page shows an `interstitial`, a `verification_page` or a widget. The person sees the page as a picture and can click, type and press
keys in it.

Choose a new random key for every request: 22 to 128 characters of `A-Z a-z 0-9 _ -`,
holding at least 128 random bits. `openssl rand -hex 16` makes a good one. Also choose
the request ID yourself, a UUID, as the link needs it.

A complete example, for an `ASSIST_ORIGIN` of `https://byparr.example.org`:

```bash
BYPARR=https://byparr.example.org
ID=$(python3 -c 'import uuid; print(uuid.uuid4())')
KEY=$(openssl rand -hex 16)

# The request stays open until the page is there or the time is up.
curl -sS "$BYPARR/v1" -H 'Content-Type: application/json' -o answer.json \
  -w 'Status %{http_code}\n' \
  -d "{\"url\":\"https://www.example.org/\",\"maxTimeout\":600,\"requestId\":\"$ID\",\"assistKey\":\"$KEY\"}" &

echo "Open $BYPARR/assist#$ID.$KEY"
wait
```

1. Give the person the link `ASSIST_ORIGIN/assist#ID.KEY`. It may be opened at once: the
   page waits until there is a check, and also shows the next one when a request meets
   several. To call a person only when needed, ask `GET /assist/ID` with the key first:
   it gives 404 until there is a check to operate.
2. The person passes the check: a click on the picture clicks the page, and there is a
   field for text and buttons for keys. The picture is new about twice a second.
3. When a check goes away, the service notices it and the request goes on by itself.
   **Done** is for the case that it does not notice.

| What happened | Answer to the `/v1` request |
|---|---|
| The check was passed | The normal answer |
| No check appeared | The normal answer; nobody was needed |
| Done, or time up, with an `interstitial` or `verification_page` still there | 408 with `challenge`, `The check is still on the page` |
| Done, or time up, with a widget still there | 200 with the page and `challenge` |

Two kinds are never handed over, as there is nothing to operate. The service waits for
them to go away by themselves. When they do not:

| Still there | Answer to the `/v1` request |
|---|---|
| `browser_notice`, after at most 20 seconds | 502 with `challenge`, `Unresolved browser check` |
| `cookie_redirect`, when the time is up | 408 with `challenge`, `Timed out while loading the page or solving the challenge` |

For a POST, the page that answers it can be handed over as well. The POST has been sent
by then, so these answers differ:

| What happened with a POST | Answer to the `/v1` request |
|---|---|
| The check on the answer was passed, or went away by itself | 409: the POST is not sent again by itself. With `replayPostOnChallenge` it is sent once more, and that answer counts; if it meets a check too that goes away, 409 |
| A widget is still on the answer | 200 with the page and `challenge`; the POST is not sent again |
| An `interstitial` or `verification_page` is still on the answer | 408 with `challenge`, `The check is still on the page` |
| A `browser_notice` or `cookie_redirect` is still on the answer | as in the table above |
| Any check but a `cookie_redirect` is still on the page of `preflightUrl` | 408 with `challenge`, `The check is still on the preflight page; the POST was not sent` |
| A `cookie_redirect` is still on the page of `preflightUrl` | 408 with `challenge`, `Timed out while loading the page or solving the challenge`; the POST was not sent, but the answer does not say so |

**Treat a POST that failed with 408 or 502 as possibly sent**, unless the detail says that
the POST was not sent. The general timeout message is the same before and after the POST,
and it can come with any check, or none, when the time ends while a page is loading.

Good to know:

- **Done does not make it a success.** The service looks at the page again and believes
  only the page.
- **With a key, the service does not try the check itself.** It hands an interstitial
  or a verification page over at once.
- **Others wait.** There is one browser. While a person works, every other browser
  request waits. Recognition and the HTTP transport go on.
- `maxTimeout` may be 1 to 600 seconds here. It starts when the request gets the
  browser, not while it waits for it. Values from 1000 on are milliseconds, as
  everywhere: 600 and 600000 are the same.
- For a POST, use `preflightUrl`: the person passes the check on that page, and the POST
  is sent afterwards. With a key, it is not sent while a known check is left there.
- Closing the `/v1` connection ends the session and frees the browser.
- When the service stops, the view stops with it.
- Anybody with the key operates that page. The key is a secret, the ID is not. Do not
  put the key into logs, and send the link over a private channel.

`/v1` refuses a key with 422 before a browser starts when assist is off, when the
request has scripts, uses the `http` or `auto` transport, or has a key or a `maxTimeout`
outside the limits (`Invalid Byparr request`), and when it did not arrive at
`ASSIST_ORIGIN` (`assistKey is accepted only at ASSIST_ORIGIN`). A 409 can also mean
that the ID is already in use.

A client of your own can use the same addresses as the page, with the key in the header
`X-Assist-Key`:

| Request | Answer |
|---|---|
| `GET /assist/ID` | `kind`, `width`, `height` and `secondsLeft` |
| `GET /assist/ID/picture` | The page as JPEG, with the `kind` in the header `X-Assist-Kind`, or 503 when there is no picture at the moment |
| `POST /assist/ID/input` | 202 when accepted, 422 when invalid, 415 when it is not JSON, 429 when 8 inputs already wait |

An input is `{"type":"click","x":100,"y":80}`, `{"type":"text","text":"abc"}` with at
most 200 characters, `{"type":"key","key":"Enter"}` or `{"type":"done"}`. **A wrong key,
a missing key, an unknown ID, a check that is not there yet and a session that has ended
all give the same 404.**

## For operators

| Variable | Default | Values |
|---|---|---|
| `CHALLENGE_REPORT` | `false` | `true` adds `challenge` to browser answers |
| `ASSIST_ORIGIN` | none | The one address of the assist view: `https://host` or `https://host:port`; `http://` only for this machine. No path |
| `RECOGNITION_BACKEND` | `off` | `worker` for the real one, `mock` for tests |
| `RECOGNITION_ADDRESS` | `unix:/run/byparr-recognition/worker.sock` | Where the worker listens |
| `RECOGNITION_QUEUE` | `4` | 0 to 16 recognition requests that may wait |
| `RECOGNITION_MOCK` | none | A JSON file with the answers of `mock` |

A wrong value stops the service at the start. `mock` looks at no picture: it gives
prepared answers. Every other picture scores 0 throughout, which is `uncertain` with
the default `minScore` and `minMargin`.

### Assist behind a proxy

A key must not travel unprotected, so the view needs `https`. The service itself speaks
only http; a proxy in front of it does the rest. The proxy must

- **set `X-Forwarded-Proto: https` itself**, replacing whatever the client sent,
- **pass `Host` on unchanged**, as the service compares it with `ASSIST_ORIGIN`,
- **be the only way in from other machines.** The service believes that header, so
  nobody else may reach its port. Publish the port on `127.0.0.1` only.

The caller sends its `/v1` request with the key to this address too, not to the port.
That opens the rest of the service there as well, and **`/v1` has no login**. Use a
private network, or let the proxy admit only the people and programs that may use it.

Caddy, which passes `Host` on by itself:

```caddyfile
byparr.example.org {
	reverse_proxy 127.0.0.1:8191 {
		header_up X-Forwarded-Proto https
	}
}
```

nginx, inside `http { }`. Requests are quiet for a long time, so the default limit of
60 seconds is too short, and recognition needs more than the default body size of 1 MiB:

```nginx
server {
    listen 443 ssl;
    server_name byparr.example.org;
    ssl_certificate     /etc/ssl/byparr.example.org.pem;
    ssl_certificate_key /etc/ssl/byparr.example.org.key;
    client_max_body_size 8m;

    location / {
        proxy_pass http://127.0.0.1:8191;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_read_timeout 3600s;
    }
}
```

`$host` has no port. For another port than 443, write `$host:8443` and the same port in
`ASSIST_ORIGIN`.

### Assist on one machine

`ASSIST_ORIGIN=http://127.0.0.1:8191` needs no proxy. Caller, person and service must
then be on the same machine, and all of them must use exactly this address, not
`localhost`. A request with `X-Forwarded-For` is refused, as it came through a proxy.

This does not work with a published container port: Docker hands such requests on from an
address of its own network, not from `127.0.0.1`. Run the service without a container,
or in the host's network.

### The recognition worker

The model runs in a container of its own, without any network. It talks to the service
through a socket in a shared volume. The steps below are for x86-64 Linux; run them in a
checkout of this repository.

1. Collect the locked packages and build the image. Only the collecting needs the
   internet:

   ```bash
   mkdir recognition-wheels
   uv export --quiet --locked --no-dev --no-emit-project --project recognition_worker \
     --format requirements-txt -o recognition-wheels/requirements.txt > /dev/null
   python3 -m pip download --no-deps --only-binary=:all: --require-hashes \
     --platform manylinux_2_17_x86_64 --platform manylinux2014_x86_64 \
     --platform manylinux_2_28_x86_64 \
     --python-version 3.14 --implementation cp --abi cp314 \
     -r recognition-wheels/requirements.txt -d recognition-wheels
   docker build -f Dockerfile.recognition -t byparr-recognition:local .
   ```

2. Fetch the model, about 150 MB. The tool pins the exact version and checks the size
   and SHA-256 of every file; it needs Python 3.14, which `uv` provides, and no packages.
   User 1000 must be able to read the folder.

   ```bash
   uv run --no-project --python 3.14 tools/recognition_model.py fetch /srv/byparr-models
   uv run --no-project --python 3.14 tools/recognition_model.py verify /srv/byparr-models
   ```

3. Start it together with the service. Your own Compose file must call the service
   `byparr`, and its image must be built from this fork and run as user 1000, as
   `Dockerfile` and `Dockerfile.custom` do.

   ```bash
   export RECOGNITION_IMAGE=byparr-recognition:local
   export RECOGNITION_MODELS=/srv/byparr-models
   docker compose -f compose.yaml -f compose.recognition.yaml up -d
   ```

`compose.recognition.yaml` switches `RECOGNITION_BACKEND` on and gives the worker no
network, a read-only file system, 2 CPUs, 1 GiB of memory and 64 processes.
`WORKER_THREADS` (1 to 4, default 2) sets how many threads the model uses.

**When something is wrong:**

- A missing or changed model file stops the worker with exit code 3 and
  `worker_model_error` in its log. It stays stopped. Fetch the model again and start it.
- When the engine inside the worker dies, the worker replaces it by itself.
- **After a reboot of the host, start the worker yourself** with the command of step 3.
  Docker does not do it (`restart: "no"`), because it cannot tell a wrong model from a
  crash.
- The service works without the worker. Only `/v1/recognize` then answers 503.

`/ready` shows it:

```json
{"recognition": {"backend": "onnx", "state": "ready", "active": 0, "queued": 0, "queueLimit": 4}}
```

`state` is `ready`, `busy`, `starting` or `unavailable`, and can be up to 10 seconds old.
Until the service has reached the worker once, `backend` is `worker`.

### What the model can and cannot do

- It sees only the middle square of a picture, reduced to 224 by 224 pixels. Crop to what
  matters before you send it.
- It cuts a label at 77 tokens, about as many short words.
- `similarity` tells shapes apart, but not reliably the same shape in another colour.
- A score is not the probability of being right. For `classify`, the scores only say how
  the labels compare with each other: one of them can win although none fits. Add a
  label for "something else", and test your labels with pictures you know.

### Measurements

Measured once, under the limits above (2 threads, 1 GiB) and with the service at 1 CPU
and 2 GiB. They show the order of magnitude on one machine and are no guarantee.

| What | Result |
|---|---|
| Start of the worker | 2.4 s |
| `classify` with 4 labels / 32 labels | 92 ms / 368 ms |
| `similarity` with 1 candidate / 16 small candidates | 120 ms / 1.4 s |
| The largest request allowed | 4.7 s (RGB PNG) to 9.6 s (lossless WebP with alpha) |
| Highest memory use of the worker | 511 MiB |
| Browser requests beside a constantly busy worker | 9 to 13 % slower |
| Fast endpoints beside a constantly busy worker, 95th percentile | under 20 ms |

Processor time the worker used for one request, read from its container's CPU counter in
the same run. It can be more than the time on the clock, as two threads work at once:

| Request | CPU time |
|---|---|
| `classify` with 4 labels / 32 labels | 0.13 s / 0.33 s |
| `similarity` with 1 candidate / 16 small candidates | 0.22 s / 1.6 s |
| The largest `similarity` request, 16 large RGB PNG | 5.0 s |

There is no CPU reading for the lossless WebP request.

The largest requests come close to the default time limit of 10 seconds: give them a
higher `X-Timeout-Ms`.
