#!/bin/sh
# usage: recognition_bench.sh CORE_IMAGE WORKER_IMAGE [quick|worker|full]
# Benchmarks the recognition worker and its effect on the core service.
# Uses only containers and volumes prefixed with byparr-bench, binds nothing
# outside loopback, and always removes its containers and volumes on exit.
set -eu

if [ "$#" -lt 2 ]; then
  echo "usage: $0 CORE_IMAGE WORKER_IMAGE [quick|worker|full]" >&2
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

run_id="$$"
prefix="byparr-bench-${run_id}"
sock_vol="${prefix}-sock"
worker_name="${prefix}-worker"
core_name="${prefix}-core"

cleanup() {
  docker rm -f "$core_name" >/dev/null 2>&1 || true
  docker rm -f "$worker_name" >/dev/null 2>&1 || true
  docker volume rm -f "$sock_vol" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

read_worker_mem_peak_mib() {
  cid=$1
  full_id=$(docker inspect -f '{{.Id}}' "$cid" 2>/dev/null || true)
  for path in \
    "/sys/fs/cgroup/system.slice/docker-${full_id}.scope/memory.peak" \
    "/sys/fs/cgroup/docker/${full_id}/memory.peak"; do
    if [ -n "$full_id" ] && [ -r "$path" ]; then
      bytes=$(cat "$path" 2>/dev/null || true)
      if [ -n "$bytes" ]; then
        awk -v b="$bytes" 'BEGIN { printf "%.1f cgroup:memory.peak\n", b / 1048576.0 }'
        return 0
      fi
    fi
  done
  sample=$(docker stats --no-stream --format '{{.MemUsage}}' "$cid" 2>/dev/null | awk '{print $1}')
  echo "${sample:-0} docker-stats:sampled"
}

check_no_restart() {
  cid=$1
  restarts=$(docker inspect -f '{{.RestartCount}}' "$cid" 2>/dev/null || echo "unknown")
  if [ "$restarts" != "0" ]; then
    echo "FAILED: container $cid RestartCount=$restarts" >&2
    return 1
  fi
  return 0
}

run_worker_bench() {
  threads=$1
  rounds=$2
  docker volume create "$sock_vol" >/dev/null
  start_ns=$(date +%s%N 2>/dev/null || echo 0)
  if [ -f tools/release/recognition.sh ]; then
    WORKER_ENGINE="$engine" WORKER_THREADS="$threads" RECOGNITION_MODELS="$models_dir" \
      sh tools/release/recognition.sh serve "$worker_image" "$worker_name" "$sock_vol" >/dev/null
  else
    # Fallback when recognition.sh is not yet present on this branch
    docker run -d --rm --name "$worker_name" \
      --network none --cpus 2 --memory 1g --memory-swap 1g --pids-limit 128 \
      --read-only --cap-drop ALL --security-opt no-new-privileges:true \
      --env "WORKER_ENGINE=$engine" --env "WORKER_THREADS=$threads" \
      --env "WORKER_ADDRESS=unix:/run/byparr-recognition/worker.sock" \
      --mount "type=volume,src=$sock_vol,dst=/run/byparr-recognition" \
      "$worker_image" >/dev/null
  fi

  mem_info=$(read_worker_mem_peak_mib "$worker_name")
  mem_mib=$(echo "$mem_info" | awk '{print $1}')
  mem_src=$(echo "$mem_info" | awk '{print $2}')

  docker run --rm --name "$core_name" --network none \
    --cpus 1 --cpu-shares 256 --memory 2g --memory-swap 2g --pids-limit 512 \
    --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    --env HOME=/tmp --env PYTHONPATH=/app \
    --tmpfs /tmp:rw,nosuid,nodev,size=256m,mode=1777 \
    --mount "type=volume,src=$sock_vol,dst=/run/byparr-recognition" \
    --mount "type=bind,src=$PWD/tools,dst=/app/tools,readonly" \
    --workdir /app --entrypoint /app/.venv/bin/python \
    "$core_image" tools/release/recognition_bench.py \
    --part worker --threads "$threads" --rounds "$rounds" \
    --peak-mem-mib "$mem_mib" --mem-source "$mem_src"

  check_no_restart "$worker_name"
  docker rm -f "$worker_name" >/dev/null 2>&1 || true
  docker volume rm -f "$sock_vol" >/dev/null 2>&1 || true
  _=$start_ns
}

case "$profile" in
  quick)
    run_worker_bench 1 3
    run_worker_bench 2 3
    ;;
  worker)
    run_worker_bench 1 5
    run_worker_bench 2 5
    ;;
  full)
    run_worker_bench 1 7
    run_worker_bench 2 7
    ;;
  *)
    echo "Unknown profile: $profile (expected quick, worker, or full)" >&2
    exit 2
    ;;
esac
