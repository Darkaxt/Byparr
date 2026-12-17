# Isolated response qualification

Use only a disposable network, an isolated candidate, a separate empty Prowlarr instance and a synthetic feed. No production proxy, library or account. Use Python 3.11+ for staging, standard-library Python 3.10+ for the fixtures. Run from the checkout root. Do not mount the Docker socket in either service.

## Offline build

Create a fresh disposable build context from the exact candidate commit. Run `python -I -B tools/stage_cleaner.py "$CONTEXT"` from the same revision on the build client before transferring the context. This downloads only the small universal 0.4.7 wheel and checks its length and SHA-256 against `uv.lock`; the destination must not exist yet. Transfer the wheel with the other inputs. The existing remote stager also includes it. Build with `docker build --network=none --pull=false -f "$CONTEXT/Dockerfile.custom" -t "$TAG" "$CONTEXT"` and the existing pinned base. Record `docker image inspect --format '{{.Id}}' "$TAG"`. Check the running candidate with `docker exec "$CANDIDATE" /app/.venv/bin/python -c "from importlib.metadata import version; print(version('lxml-html-clean'))"` (must be 0.4.7). Never substitute the development environment version for the image check.

## Document cases

Set `ORIGIN` to the fixture HTTP origin reachable from both isolated services, including its port; `API` to the candidate base URL reachable by the driver; `CANDIDATE` to the exact candidate container name. Use no trailing paths. `MODE` is a new task-owned file readable by the fixture process. Bind only on the dedicated test interface.

```sh
printf 'setup\n' > "$MODE"
python -I -B tests/fixtures/responses/server.py --bind "$BIND" --port 8787 --origin "$ORIGIN" --mode "$MODE"
```

In another shell on the Docker host run `python -I -B tests/fixtures/responses/driver.py --api "$API" --origin "$ORIGIN" --container "$CANDIDATE"`. No credentials required. The driver reports 11 cases; each must return its expected status and body, leave admission inactive with zero waiters, forget the UUID, and have no browser/driver names in the container process snapshot. Independently inspect unexpected processes, restart counts and resource events. A binary navigation may fail before the response handler: the driver reports the sanitized 502 separately from an explicit unsupported MIME 502. A navigation failure alone does not prove that the MIME branch ran. No document can trigger another submission by the harness. The PDF is blank and the EPUB is a synthetic ZIP, not a transfer target for a real client.

## Proxied search failure and recovery

1. In the throwaway Prowlarr instance add a FlareSolverr proxy pointing to the candidate base URL **as seen by Prowlarr**, with a unique test tag, 120-second timeout and queue waiting if supported. Use only a disposable configuration. A proxy connectivity test alone is not evidence of this workflow. If its built-in external test cannot run on the isolated network, use the test instance's supported save-without-validation option and verify the actual proxy traffic below. Do not route through production.
2. In `setup` mode add a Generic Torznab indexer using the same tag, base URL `$ORIGIN`, API path `/api`, query search enabled, Books category (7000) or all categories. Leave the key blank if supported or use a dummy fixture value. Save and run a manual search restricted to that indexer for `Fixture`. Expect `setup native-feed` and one `Fixture Recovery Book` result. Never grab it. The fixture serves capabilities in every mode.
3. Run `printf 'fail\n' > "$MODE"`. Start a fresh manual search on the same indexer for `Fixture Recovery`. The native request gets a synthetic proxy-triggering 503; the browser gets the 200 notice. Confirm `fail native-trigger` then `fail browser-document`, candidate 502, no `fail native-feed`, no release and one failed search recorded after bounded caller retries. Leave mode unchanged until the search has finished. Record counts, not raw URLs or headers. Check candidate readiness and process exit as above.
4. Run `printf 'recover\n' > "$MODE"`. If the caller has put the indexer in backoff, respect its reported eligibility time, then issue a new search for `Fixture Recovery Book`. Require `recover native-trigger`, `recover browser-document` and `recover native-feed` in order. The browser now sees an ordinary page with a synthetic session marker; the native retry receives valid RSS. Confirm the result by title, a successful search event and normal indexer status. A cached result or a successful proxy Test button does not qualify. If the fixture records the wrong sequence, report the mismatch; do not infer success from the UI alone.
5. End the fixture server, remove only the task-owned mode file, test services, scratch and network after evidence collection. Never print live keys, cookies, or raw service logs.
