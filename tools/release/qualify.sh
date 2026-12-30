#!/bin/sh
# usage: qualify.sh [all]   (in the staged build folder on the server)
# Builds the staged revision offline, then runs the suite, the real-Firefox
# transport fixture and the live relay and Prowlarr checks side by side. "all" adds
# the slow browser fixtures. Only a complete pass writes QUALIFIED, which swap.py needs.
set -e
rm -f QUALIFIED ./*.out ./*.status
revision=$(cat REVISION)
image=$(docker build --network=none --pull=false -q -f Dockerfile.custom -t "local/byparr-post:cand-$(echo "$revision" | cut -c1-7)" .)
firefox=$(docker run --rm --network none --entrypoint sh "$image" -c 'ls /cache/invisible-playwright/firefox-*/firefox')
set +e
# These need public websites.
online="not test_bypass and not test_json_api and not test_health_check and not test_pdf_handling and not test_owui_load_basic and not test_owui_load_multiple_urls and not test_owui_load_invalid_url_graceful and not test_owui_load_accepts_valid_key"

run() { # NAME COMMAND...   keep the output and the real exit status
  name=$1; shift
  "$@" > "$name.out" 2>&1
  echo $? > "$name.status"
}
box() { sh tools/release/container.sh "$image" "$@"; }
suite() { box test -m pytest -q -p no:cacheprovider -W ignore --tb=short "$@" -k "$online"; }
# The limit ends a hang; it does not judge speed on a busy server.
fixture() { timeout 480 sh tools/release/container.sh "$image" test tools/offline_browser.py --binary "$firefox" "$1"; }
fixtures() { for each in "$@"; do run "$each" fixture "$each"; done; }
live() {
  # Everything below uses this ID: never a container somebody else started.
  id=$(box serve main.py) || return 1
  trap 'docker stop "$id" > /dev/null' EXIT INT TERM HUP
  docker network connect --alias byparr-cand lidarr-stack_default "$id" || return 1
  for _ in $(seq 60); do curl -fs 127.0.0.1:8193/ready > /dev/null && break; sleep 0.5; done
  timeout 170 python3 tools/release/live.py --candidate
  result=$?
  docker logs "$id" > candidate.log 2>&1 && [ -s candidate.log ] || { echo "FAILED log not readable"; result=1; }
  # grep exits 1 when it read the whole log and found nothing; 2 is an error.
  grep -A 60 Traceback candidate.log; [ $? = 1 ] || { echo "FAILED errors in the log"; result=1; }
  grep -ciE 'natomanga|webtoon|cf_clearance|postman' candidate.log; [ $? = 1 ] || { echo "FAILED names or cookies in the log"; result=1; }
  # A candidate left running is a failure too; the trap covers interruptions.
  trap - EXIT
  docker stop "$id" > /dev/null || { echo "FAILED candidate still running"; result=1; }
  return $result
}

expected="relay suite transport_modes_integration shutdown_integration live"
run relay suite tests/relay_test.py &
run suite suite tests --ignore tests/relay_test.py &
fixtures transport_modes_integration shutdown_integration &
(run live live) &
wait
if [ "$1" = all ]; then
  slow="script_integration assist_integration javascript_interstitial_integration redirect_integration challenge_report_integration browser_integration challenge_assist_integration shutdown_mixed_integration challenge_classification_integration"
  expected="$expected $slow"
  # Three browsers at once, in groups of about the same length: more only slow
  # each other down.
  fixtures script_integration browser_integration &
  fixtures javascript_interstitial_integration challenge_assist_integration &
  fixtures challenge_report_integration assist_integration redirect_integration \
    challenge_classification_integration shutdown_mixed_integration &
  wait
fi
failed=0
for name in $expected; do
  status=$(cat "$name.status" 2> /dev/null || echo missing)
  echo "== $name: exit $status"
  if [ "$status" = 0 ]; then tail -n 12 "$name.out" | grep -E "passed|^ok|^PASS"; else tail -n 25 "$name.out"; failed=1; fi
done
if [ $failed = 0 ] && echo "$revision $image" > QUALIFIED && grep -qx "$revision $image" QUALIFIED; then
  echo "QUALIFIED $revision $image"
else
  rm -f QUALIFIED
  echo "NOT QUALIFIED"
  exit 1
fi
