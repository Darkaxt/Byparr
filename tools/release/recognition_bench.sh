#!/bin/sh
# usage: recognition_bench.sh CORE_IMAGE WORKER_IMAGE [quick|worker|service-http|service-v1|service-epub|service-load|service-browser]
# Benchmarks the recognition worker (part a) and its effect on the core service
# (part b). Optional BENCH_ROUNDS overrides the round count of any profile.
# Uses only containers and volumes prefixed with byparr-bench, binds nothing
# outside loopback, and always removes its containers and volumes.
set -eu

if [ "$#" -lt 2 ]; then
  echo "usage: $0 CORE_IMAGE WORKER_IMAGE [quick|worker|service-http|service-v1|service-epub|service-load|service-browser]" >&2
  exit 2
fi

core_image=$1
worker_image=$2
profile=${3:-quick}
engine=${WORKER_ENGINE:-onnx}
models_dir=${RECOGNITION_MODELS:-}

if [ "$engine" != "fixture" ] && [ -z "$models_dir" ]; then
  echo "RECOGNITION_MODELS must be set when WORKER_ENGINE=$engine" >&2
  exit 2
fi

if [ ! -f tools/release/recognition.sh ]; then
  echo "tools/release/recognition.sh is required to start the worker container" >&2
  exit 2
fi

run_id="$$"
prefix="byparr-bench-${run_id}"
worker_name="${prefix}-worker"
sock_vol="${worker_name}-sock"
driver_name="${prefix}-driver"
off_name="${prefix}-off"
busy_name="${prefix}-busy"
unavail_name="${prefix}-unavail"
tmp_dir=""

cleanup() {
  for c in "$off_name" "$busy_name" "$unavail_name" "$driver_name" "$worker_name"; do
    docker rm -f "$c" >/dev/null 2>&1 || true
  done
  docker volume rm -f "$sock_vol" >/dev/null 2>&1 || true
  if [ -n "$tmp_dir" ] && [ -d "$tmp_dir" ]; then
    rm -rf "$tmp_dir" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/${prefix}.XXXXXX")

dump_logs() {
  cid=$1
  echo "--- last 20 log lines of $cid ---" >&2
  docker logs --tail 20 "$cid" >&2 2>&1 || true
  echo "--- end logs of $cid ---" >&2
}

read_cpu_usec() {
  cid=$1
  timeout 15 docker exec "$cid" awk '/^usage_usec /{print $2}' /sys/fs/cgroup/cpu.stat 2>/dev/null || echo ""
}

read_mem_peak_mib() {
  cid=$1
  bytes=$(timeout 15 docker exec "$cid" cat /sys/fs/cgroup/memory.peak 2>/dev/null || true)
  if [ -n "$bytes" ]; then
    awk -v b="$bytes" 'BEGIN { printf "%.1f cgroup:memory.peak\n", b / 1048576.0 }'
    return 0
  fi
  sample=$(timeout 15 docker stats --no-stream --format '{{.MemUsage}}' "$cid" 2>/dev/null | awk '{print $1}')
  echo "${sample:-0} docker-stats:sampled"
}

check_container_healthy() {
  cid=$1
  is_worker=${2:-0}
  state=$(docker inspect -f '{{.State.Running}} {{.State.OOMKilled}}' "$cid" 2>/dev/null || echo "missing")
  if [ "$state" != "true false" ]; then
    echo "FAILED: container $cid unhealthy (Running OOMKilled: $state)" >&2
    dump_logs "$cid"
    return 1
  fi
  if [ "$is_worker" = 1 ]; then
    if docker logs "$cid" 2>&1 | grep -Eq 'child_restart_backoff|child_start_failed|worker_model_error'; then
      echo "FAILED: worker $cid logged child restart or model error" >&2
      dump_logs "$cid"
      return 1
    fi
  fi
  return 0
}

start_worker() {
  threads=$1
  RECOGNITION_NAME="$worker_name" WORKER_ENGINE="$engine" WORKER_THREADS="$threads" \
    RECOGNITION_MODELS="$models_dir" \
    sh tools/release/recognition.sh "$worker_image" serve >/dev/null
}

stop_worker() {
  docker rm -f "$worker_name" >/dev/null 2>&1 || true
  docker volume rm -f "$sock_vol" >/dev/null 2>&1 || true
}

start_core_service() {
  cname=$1
  port=$2
  shift 2
  # Production limits of compose.production.yaml, sharing driver loopback.
  # No --cpu-shares: production uses default 1024 so the service outranks the worker's 256.
  # shellcheck disable=SC2046 - the tmpfs list is meant to split
  docker run -d --rm --name "$cname" --network "container:$driver_name" \
    --cpus 1 --memory 2g --memory-swap 2g --pids-limit 512 \
    --read-only --cap-drop ALL --security-opt no-new-privileges:true --no-healthcheck \
    --env HOME=/tmp --env PYTHONPATH=/app --env HOST=127.0.0.1 --env "PORT=$port" \
    --env BYPARR_EPUB_ORIGIN=http://127.0.0.1:18190 --env LOG_LEVEL=WARNING \
    --shm-size 256m --tmpfs /tmp:rw,nosuid,nodev,size=256m,mode=1777 \
    $(for cache in invisible-playwright/fonts:8m invisible-playwright/geoip:256m mozilla:8m fontconfig:8m mesa_shader_cache:16m; do
      echo "--tmpfs /cache/${cache%:*}:rw,nosuid,nodev,size=${cache#*:},uid=1000,gid=1000"
    done) \
    --mount "type=bind,src=$PWD/tools,dst=/app/tools,readonly" \
    "$@" \
    --workdir /app --entrypoint /app/.venv/bin/python \
    "$core_image" tools/release/recognition_bench.py \
    --serve --offline-browser-binary "$firefox_bin" >/dev/null
}

run_worker_part() {
  threads=$1
  rounds=$2
  warmup=1
  total_jobs=$((rounds + warmup))
  rows_file="$tmp_dir/worker-${threads}.json"
  start_worker "$threads"
  started_at=$(docker inspect -f '{{.State.StartedAt}}' "$worker_name" 2>/dev/null || true)

  wait_rc=0
  start_ms=$(timeout 120 docker run --rm --network none \
    --cpus 1 --memory 1g --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    --env HOME=/tmp --env PYTHONPATH=/app \
    --mount "type=volume,src=$sock_vol,dst=/run/byparr-recognition" \
    --mount "type=bind,src=$PWD/tools,dst=/app/tools,readonly" \
    --workdir /app --entrypoint /app/.venv/bin/python \
    "$core_image" tools/release/recognition_bench.py \
    --part wait-ready --timeout 90 --started-at "$started_at") || wait_rc=$?
  if [ "$wait_rc" != 0 ]; then
    echo "FAILED: worker wait-ready exited $wait_rc (threads=$threads)" >&2
    dump_logs "$worker_name"
    stop_worker
    return 1
  fi

  printf '[' > "$rows_file"
  first=1
  for case_name in classify-4-small classify-32-small classify-32-large \
                   similarity-1-small similarity-16-small similarity-16-large; do
    cpu_before=$(read_cpu_usec "$worker_name")
    case_rc=0
    case_json=$(timeout 180 docker run --rm --network none \
      --cpus 1 --memory 1g --read-only --cap-drop ALL --security-opt no-new-privileges:true \
      --env HOME=/tmp --env PYTHONPATH=/app \
      --mount "type=volume,src=$sock_vol,dst=/run/byparr-recognition" \
      --mount "type=bind,src=$PWD/tools,dst=/app/tools,readonly" \
      --workdir /app --entrypoint /app/.venv/bin/python \
      "$core_image" tools/release/recognition_bench.py \
      --part worker --case "$case_name" --threads "$threads" \
      --rounds "$rounds" --warmup "$warmup" --json) || case_rc=$?
    if [ "$case_rc" = 124 ]; then
      echo "FAILED: worker case $case_name timed out after 180s" >&2
      dump_logs "$worker_name"
      stop_worker
      return 1
    fi
    if [ "$case_rc" != 0 ]; then
      echo "WARNING: worker case $case_name exited $case_rc" >&2
      dump_logs "$worker_name"
    fi
    cpu_after=$(read_cpu_usec "$worker_name")
    cpu_per_job="null"
    if [ -n "$cpu_before" ] && [ -n "$cpu_after" ]; then
      cpu_per_job=$(awk -v a="$cpu_after" -v b="$cpu_before" -v n="$total_jobs" \
        'BEGIN { printf "%.6f", (a - b) / 1000000.0 / n }')
    fi
    row_obj=$(echo "$case_json" | sed 's/^\[//; s/\]$//' | sed "s/\"cpu_sec_per_job\": null/\"cpu_sec_per_job\": $cpu_per_job/")
    if [ "$first" = 0 ]; then printf ',' >> "$rows_file"; fi
    first=0
    printf '%s' "$row_obj" >> "$rows_file"
  done
  printf ']\n' >> "$rows_file"

  mem_info=$(read_mem_peak_mib "$worker_name")
  mem_mib=$(echo "$mem_info" | awk '{print $1}')
  mem_src=$(echo "$mem_info" | awk '{print $2}')

  unhealthy=0
  check_container_healthy "$worker_name" 1 || unhealthy=1

  sed "s/\"peak_mem_mib\": null/\"peak_mem_mib\": $mem_mib/g; s/\"mem_source\": \"unavailable\"/\"mem_source\": \"$mem_src\"/g" \
    "$rows_file" > "$rows_file.final"

  rc=0
  timeout 60 docker run --rm --network none \
    --cpus 1 --memory 512m --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    --env HOME=/tmp --env PYTHONPATH=/app \
    --mount "type=bind,src=$PWD/tools,dst=/app/tools,readonly" \
    --mount "type=bind,src=$rows_file.final,dst=/tmp/rows.json,readonly" \
    --workdir /app --entrypoint /app/.venv/bin/python \
    "$core_image" tools/release/recognition_bench.py \
    --part format-worker --input-file /tmp/rows.json \
    --start-time-ms "$start_ms" --peak-mem-mib "$mem_mib" \
    --mem-source "$mem_src" --restarts "$unhealthy" || rc=$?

  stop_worker
  return "$rc"
}

run_service_part() {
  suite=$1
  rounds=$2
  quick_flag=${3:-0}
  case "$suite" in
    http) per_round=5 ;;
    v1|epub|load) per_round=30 ;;
    *) per_round=90 ;;
  esac
  svc_timeout=$((120 + (rounds + 1) * per_round))
  driver_sleep=$((svc_timeout + 300))
  firefox_bin=$(timeout 30 docker run --rm --network none --entrypoint sh "$core_image" \
    -c 'ls /cache/invisible-playwright/firefox-*/firefox')

  start_worker 2

  docker run -d --rm --name "$driver_name" --network none \
    --cpus 2 --memory 1g --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    --env HOME=/tmp --env PYTHONPATH=/app \
    --mount "type=volume,src=$sock_vol,dst=/run/byparr-recognition" \
    --mount "type=bind,src=$PWD/tools,dst=/app/tools,readonly" \
    --workdir /app --entrypoint /bin/sleep "$core_image" "$driver_sleep" >/dev/null

  wait_rc=0
  timeout 120 docker exec "$driver_name" /app/.venv/bin/python tools/release/recognition_bench.py \
    --part wait-ready --timeout 90 >/dev/null || wait_rc=$?
  if [ "$wait_rc" != 0 ]; then
    echo "FAILED: worker wait-ready in service part exited $wait_rc" >&2
    dump_logs "$worker_name"
    return 1
  fi

  start_core_service "$off_name" 18191
  start_core_service "$busy_name" 18192 \
    --env RECOGNITION_BACKEND=worker \
    --env RECOGNITION_ADDRESS=unix:/run/byparr-recognition/worker.sock \
    --mount "type=volume,src=$sock_vol,dst=/run/byparr-recognition"
  start_core_service "$unavail_name" 18193 \
    --env RECOGNITION_BACKEND=worker \
    --env RECOGNITION_ADDRESS=unix:/run/byparr-recognition/missing.sock

  ready_rc=0
  timeout 45 docker exec "$driver_name" /app/.venv/bin/python -c '
import asyncio, sys, time
import httpx
async def wait_all():
    deadline = time.perf_counter() + 30.0
    urls = ["http://127.0.0.1:18191/ready", "http://127.0.0.1:18192/ready", "http://127.0.0.1:18193/ready"]
    async with httpx.AsyncClient(trust_env=False) as c:
        for u in urls:
            while time.perf_counter() < deadline:
                try:
                    r = await c.get(u, timeout=2.0)
                    if r.status_code == 200:
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.2)
            else:
                sys.exit(f"Timed out waiting for {u}")
asyncio.run(wait_all())
' || ready_rc=$?
  if [ "$ready_rc" != 0 ]; then
    echo "FAILED: core services did not become ready (exit $ready_rc)" >&2
    for cname in "$off_name" "$busy_name" "$unavail_name" "$worker_name"; do
      dump_logs "$cname"
    done
    return 1
  fi

  extra_args=""
  if [ "$quick_flag" = 1 ]; then
    extra_args="$extra_args --quick"
  fi
  if [ "$engine" = "fixture" ]; then
    extra_args="$extra_args --fixture-engine"
  fi

  rc=0
  # shellcheck disable=SC2086 - extra_args holds optional flags
  timeout "$svc_timeout" docker exec "$driver_name" /app/.venv/bin/python tools/release/recognition_bench.py \
    --part service --suite "$suite" --rounds "$rounds" --warmup 1 \
    --fixture-port 18190 \
    --url-off http://127.0.0.1:18191 \
    --url-busy http://127.0.0.1:18192 \
    --url-unavailable http://127.0.0.1:18193 $extra_args || rc=$?
  if [ "$rc" = 124 ]; then
    echo "FAILED: service benchmark ($suite) timed out after ${svc_timeout}s" >&2
    for cname in "$worker_name" "$off_name" "$busy_name" "$unavail_name"; do
      dump_logs "$cname"
    done
    rc=1
  elif [ "$rc" = 4 ]; then
    for cname in "$worker_name" "$off_name" "$busy_name" "$unavail_name"; do
      dump_logs "$cname"
    done
    rc=1
  fi

  check_container_healthy "$worker_name" 1 || rc=1
  for cname in "$off_name" "$busy_name" "$unavail_name"; do
    check_container_healthy "$cname" 0 || rc=1
  done

  for c in "$off_name" "$busy_name" "$unavail_name" "$driver_name"; do
    docker rm -f "$c" >/dev/null 2>&1 || true
  done
  stop_worker
  return "$rc"
}

overall_rc=0
merge_rc() {
  code=$1
  if [ "$code" = 1 ] || [ "$code" = 4 ]; then
    overall_rc=1
  elif [ "$code" = 3 ] && [ "$overall_rc" = 0 ]; then
    overall_rc=3
  fi
}

case "$profile" in
  quick)
    r=0; run_worker_part 2 "${BENCH_ROUNDS:-3}" || r=$?; merge_rc "$r"
    r=0; run_service_part all "${BENCH_ROUNDS:-3}" 1 || r=$?; merge_rc "$r"
    ;;
  worker)
    r=0; run_worker_part 1 "${BENCH_ROUNDS:-5}" || r=$?; merge_rc "$r"
    r=0; run_worker_part 2 "${BENCH_ROUNDS:-5}" || r=$?; merge_rc "$r"
    ;;
  service-http)
    r=0; run_service_part http "${BENCH_ROUNDS:-150}" 0 || r=$?; merge_rc "$r"
    ;;
  service-v1)
    r=0; run_service_part v1 "${BENCH_ROUNDS:-25}" 0 || r=$?; merge_rc "$r"
    ;;
  service-epub)
    r=0; run_service_part epub "${BENCH_ROUNDS:-25}" 0 || r=$?; merge_rc "$r"
    ;;
  service-load)
    r=0; run_service_part load "${BENCH_ROUNDS:-25}" 0 || r=$?; merge_rc "$r"
    ;;
  service-browser)
    r=0; run_service_part browser "${BENCH_ROUNDS:-25}" 0 || r=$?; merge_rc "$r"
    ;;
  *)
    echo "Unknown profile: $profile (expected quick, worker, service-http, service-v1, service-epub, service-load, or service-browser)" >&2
    exit 2
    ;;
esac

exit "$overall_rc"
