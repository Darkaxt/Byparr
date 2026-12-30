#!/bin/sh
# usage: recognition_bench.sh CORE_IMAGE WORKER_IMAGE [worker|service]
# Measures the recognition worker (worker, the default) or its effect on the core
# service (service). It judges no figure: it exits 1 only when a request failed or
# a container died. Uses only containers and volumes prefixed with byparr-bench,
# binds nothing outside loopback, and always removes its containers and volumes.
set -eu

if [ "$#" -lt 2 ]; then
  echo "usage: $0 CORE_IMAGE WORKER_IMAGE [worker|service]" >&2
  exit 2
fi

core_image=$1
worker_image=$2
profile=${3:-worker}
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

cleanup() {
  for c in "$off_name" "$busy_name" "$unavail_name" "$driver_name" "$worker_name"; do
    docker rm -f "$c" >/dev/null 2>&1 || true
  done
  docker volume rm -f "$sock_vol" >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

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

# A client container on the worker's socket, without any network.
worker_client() {
  limit=$1
  shift
  timeout "$limit" docker run --rm --network none \
    --cpus 1 --memory 1g --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    --env HOME=/tmp --env PYTHONPATH=/app \
    --mount "type=volume,src=$sock_vol,dst=/run/byparr-recognition" \
    --mount "type=bind,src=$PWD/tools,dst=/app/tools,readonly" \
    --workdir /app --entrypoint /app/.venv/bin/python \
    "$core_image" tools/release/recognition_bench.py "$@"
}

run_worker_part() {
  threads=$1
  rounds=5
  warmup=1
  rc=0
  start_worker "$threads"
  started_at=$(docker inspect -f '{{.State.StartedAt}}' "$worker_name" 2>/dev/null || true)
  if ! start_ms=$(worker_client 120 --part wait-ready --timeout 90 --started-at "$started_at"); then
    echo "FAILED: worker did not become ready (threads=$threads)" >&2
    dump_logs "$worker_name"
    stop_worker
    return 1
  fi

  echo "Worker with $threads threads, ready after $start_ms ms"
  echo
  echo "| Case | Samples | Failed | Median (ms) | P95 (ms) | CPU s/job |"
  echo "| --- | ---: | ---: | ---: | ---: | ---: |"
  for case_name in classify-4-small classify-32-small classify-32-large \
                   similarity-1-small similarity-16-small similarity-16-large; do
    cpu_before=$(read_cpu_usec "$worker_name")
    case_rc=0
    row=$(worker_client 180 --part worker --case "$case_name" \
      --rounds "$rounds" --warmup "$warmup") || case_rc=$?
    cpu_after=$(read_cpu_usec "$worker_name")
    if [ "$case_rc" != 0 ]; then
      echo "FAILED: worker case $case_name exited $case_rc" >&2
      dump_logs "$worker_name"
      rc=1
    fi
    cpu_per_job="-"
    if [ -n "$cpu_before" ] && [ -n "$cpu_after" ]; then
      cpu_per_job=$(awk -v a="$cpu_after" -v b="$cpu_before" -v n="$((rounds + warmup))" \
        'BEGIN { printf "%.3f", (a - b) / 1000000.0 / n }')
    fi
    echo "${row:-| $case_name | - | - | - | - |} $cpu_per_job |"
  done
  echo
  echo "Peak memory (MiB): $(read_mem_peak_mib "$worker_name")"
  echo

  check_container_healthy "$worker_name" 1 || rc=1
  stop_worker
  return "$rc"
}

run_service_part() {
  rounds=20
  svc_timeout=$((120 + (rounds + 1) * 90))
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

  rc=0
  timeout "$svc_timeout" docker exec "$driver_name" /app/.venv/bin/python tools/release/recognition_bench.py \
    --part service --rounds "$rounds" --warmup 1 \
    --fixture-port 18190 \
    --url-off http://127.0.0.1:18191 \
    --url-busy http://127.0.0.1:18192 \
    --url-unavailable http://127.0.0.1:18193 || rc=$?
  if [ "$rc" != 0 ]; then
    echo "FAILED: service measurement exited $rc (124: timed out after ${svc_timeout}s)" >&2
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

failed=0  # not rc: the functions share that name
case "$profile" in
  worker)
    run_worker_part 1 || failed=1
    run_worker_part 2 || failed=1
    ;;
  service)
    run_service_part || failed=1
    ;;
  *)
    echo "Unknown profile: $profile (expected worker or service)" >&2
    exit 2
    ;;
esac
exit "$failed"
