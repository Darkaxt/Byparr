#!/bin/sh
# usage: recognition.sh IMAGE test|serve ARGS...   (run in the build folder)
# test:  disposable container without network, with the staged test packages
# serve: background candidate "byparr-recognition-cand" with a tmpfs socket volume;
#        prints its ID and the command to remove it.
# Same limits as compose.recognition.yaml.
set -e
image=$1; mode=$2; shift 2
if [ "$mode" != test ] && [ "$mode" != serve ]; then
  echo "usage: recognition.sh IMAGE test|serve ARGS..." >&2
  exit 2
fi

if [ "$mode" = serve ]; then
  vol_name="byparr-recognition-sock"
  docker volume create \
    --driver local \
    --opt type=tmpfs \
    --opt device=tmpfs \
    --opt o=uid=1000,gid=1000,mode=0700,size=1m \
    "$vol_name" > /dev/null
  if [ -n "${RECOGNITION_MODELS:-}" ]; then
    cid=$(docker run -d --name byparr-recognition-cand \
      --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true \
      --user 1000:1000 --cpus 2.0 --cpu-shares 256 --memory 1g --memory-swap 1g --pids-limit 64 \
      --no-healthcheck --stop-timeout 10 \
      --tmpfs /tmp:rw,nosuid,nodev,size=64m,mode=1777 \
      --mount "type=volume,src=$vol_name,dst=/run/byparr-recognition" \
      --mount "type=bind,src=$RECOGNITION_MODELS,dst=/models,readonly" \
      "$image" "$@")
  else
    cid=$(docker run -d --name byparr-recognition-cand \
      --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true \
      --user 1000:1000 --cpus 2.0 --cpu-shares 256 --memory 1g --memory-swap 1g --pids-limit 64 \
      --no-healthcheck --stop-timeout 10 \
      --tmpfs /tmp:rw,nosuid,nodev,size=64m,mode=1777 \
      --mount "type=volume,src=$vol_name,dst=/run/byparr-recognition" \
      "$image" "$@")
  fi
  printf '%s\n' "$cid"
  printf 'Remove with: docker rm -f byparr-recognition-cand && docker volume rm %s\n' "$vol_name" >&2
  exit 0
fi

if [ -n "${RECOGNITION_MODELS:-}" ]; then
  exec docker run --rm \
    --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    --user 1000:1000 --cpus 2.0 --cpu-shares 256 --memory 1g --memory-swap 1g --pids-limit 64 \
    --no-healthcheck --stop-timeout 10 \
    --tmpfs /tmp:rw,nosuid,nodev,size=64m,mode=1777 \
    --env PYTHONPATH=/app:/probe/libs \
    --mount "type=bind,src=$PWD/tests,dst=/app/tests,readonly" \
    --mount "type=bind,src=$PWD/libs,dst=/probe/libs,readonly" \
    --mount "type=bind,src=$RECOGNITION_MODELS,dst=/models,readonly" \
    --workdir /app --entrypoint python "$image" "$@"
fi

exec docker run --rm \
  --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true \
  --user 1000:1000 --cpus 2.0 --cpu-shares 256 --memory 1g --memory-swap 1g --pids-limit 64 \
  --no-healthcheck --stop-timeout 10 \
  --tmpfs /tmp:rw,nosuid,nodev,size=64m,mode=1777 \
  --env PYTHONPATH=/app:/probe/libs \
  --mount "type=bind,src=$PWD/tests,dst=/app/tests,readonly" \
  --mount "type=bind,src=$PWD/libs,dst=/probe/libs,readonly" \
  --workdir /app --entrypoint python "$image" "$@"
