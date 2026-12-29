#!/bin/sh
# usage: recognition.sh IMAGE test|serve ARGS...   (run in the build folder)
# test:  disposable container without network, with the staged test packages
# serve: background candidate "$RECOGNITION_NAME" (default byparr-recognition-cand)
#        with a tmpfs socket volume "$RECOGNITION_NAME-sock"; prints its ID and
#        the command to remove it.
# Same limits as compose.recognition.yaml.
set -e
image=$1; mode=$2; shift 2
if [ "$mode" != test ] && [ "$mode" != serve ]; then
  echo "usage: recognition.sh IMAGE test|serve ARGS..." >&2
  exit 2
fi

name=${RECOGNITION_NAME:-byparr-recognition-cand}
vol_name="${name}-sock"

if [ "$mode" = serve ]; then
  docker volume create \
    --driver local \
    --opt type=tmpfs \
    --opt device=tmpfs \
    --opt o=uid=1000,gid=1000,mode=0700,size=1m \
    "$vol_name" > /dev/null
  set -- -d --name "$name" \
    --mount "type=volume,src=$vol_name,dst=/run/byparr-recognition" \
    "$image" "$@"
else
  set -- --rm \
    --env PYTHONPATH=/app:/probe/libs \
    --env PYTEST_ADDOPTS=--noconftest \
    --mount "type=bind,src=$PWD/tests,dst=/app/tests,readonly" \
    --mount "type=bind,src=$PWD/tools,dst=/app/tools,readonly" \
    --mount "type=bind,src=$PWD/libs,dst=/probe/libs,readonly" \
    --workdir /app --entrypoint python \
    "$image" "$@"
fi

if [ -n "${RECOGNITION_MODELS:-}" ]; then
  set -- --mount "type=bind,src=$RECOGNITION_MODELS,dst=/models,readonly" "$@"
fi
if [ -n "${WORKER_ENGINE:-}" ]; then
  set -- --env "WORKER_ENGINE=$WORKER_ENGINE" "$@"
fi
if [ -n "${WORKER_THREADS:-}" ]; then
  set -- --env "WORKER_THREADS=$WORKER_THREADS" "$@"
fi

set -- \
  --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true \
  --user 1000:1000 --cpus 2.0 --cpu-shares 256 --memory 1g --memory-swap 1g --pids-limit 64 \
  --no-healthcheck --stop-timeout 10 \
  --tmpfs /tmp:rw,nosuid,nodev,size=64m,mode=1777 \
  "$@"

if [ "$mode" = serve ]; then
  cid=$(docker run "$@")
  printf '%s\n' "$cid"
  printf 'Remove with: docker rm -f %s && docker volume rm %s\n' "$name" "$vol_name" >&2
  exit 0
fi

exec docker run "$@"
