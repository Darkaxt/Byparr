#!/bin/sh
# usage: qualify.sh SHA [all]   (run in the staged build folder on the server)
# Builds the image offline, then runs the suite, the real-Firefox fixtures and the
# live relay and Prowlarr checks side by side. "all" adds the slow browser fixtures.
sha=$1; image=local/byparr-post:cand-$sha
docker build --network=none --pull=false -q -f Dockerfile.custom -t "$image" . || exit 1
box() { sh tools/release/container.sh "$image" "$@"; }
firefox=$(docker run --rm --network none --entrypoint sh "$image" -c 'ls /cache/invisible-playwright/firefox-*/firefox')
# These need public websites.
online="not test_bypass and not test_json_api and not test_health_check and not test_pdf_handling and not test_owui_load_basic and not test_owui_load_multiple_urls and not test_owui_load_invalid_url_graceful and not test_owui_load_accepts_valid_key"
suite() { box test -m pytest -q -p no:cacheprovider -W ignore --tb=short "$@" -k "$online" 2>&1 | tail -n 12; }
fixtures() {
  for name in "$@"; do
    if timeout 240 sh tools/release/container.sh "$image" test tools/offline_browser.py --binary "$firefox" "$name" > "$name.log" 2>&1
    then echo "ok $name, $(grep -c ^PASS "$name.log") checks"; else echo "FAILED $name"; tail -n 8 "$name.log"; fi
  done
}
live() {
  box serve main.py > /dev/null
  docker network connect --alias byparr-cand lidarr-stack_default byparr-cand
  for _ in $(seq 60); do curl -fs 127.0.0.1:8193/ready > /dev/null && break; sleep 0.5; done
  timeout 170 python3 tools/release/live.py --candidate
  echo "tracebacks $(docker logs byparr-cand 2>&1 | grep -c Traceback), names or cookies logged $(docker logs byparr-cand 2>&1 | grep -ciE 'natomanga|webtoon|cf_clearance|postman')"
  docker stop byparr-cand > /dev/null
}
suite tests/relay_test.py > a.out & suite tests --ignore tests/relay_test.py > b.out &
fixtures transport_modes_integration > c.out & live > d.out 2>&1 &
wait
if [ "$2" = all ]; then
  fixtures script_integration > e.out & fixtures javascript_interstitial_integration > f.out &
  fixtures browser_integration redirect_integration challenge_classification_integration > g.out &
  wait
fi
for part in *.out; do echo "== $part"; cat "$part"; rm "$part"; done
