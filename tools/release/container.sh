#!/bin/sh
# usage: container.sh IMAGE test|serve ARGS...   (run in the build folder)
# test:  disposable container without network, with the staged test packages
# serve: background candidate "byparr-cand" on 127.0.0.1:8193; prints its ID
# Same limits as production.
set -e
image=$1; mode=$2; shift 2
if [ "$mode" = serve ]; then
  set -- -d --name byparr-cand -p 127.0.0.1:8193:8191 --dns 76.76.2.22 --dns 1.1.1.1 \
    --dns 9.9.9.9 --env PYTHONPATH=/app "$image" "$@"
else
  set -- --network none --env PYTHONPATH=/app:/probe/libs "$image" "$@"
fi
# shellcheck disable=SC2046 - the option list is meant to split
exec docker run --rm --cpus 1 --cpu-shares 256 --memory 2g --memory-swap 2g --pids-limit 512 \
  --read-only --cap-drop ALL --security-opt no-new-privileges:true --no-healthcheck \
  --env HOME=/tmp --shm-size 256m --tmpfs /tmp:rw,nosuid,nodev,size=256m,mode=1777 \
  $(for cache in invisible-playwright/fonts:8m invisible-playwright/geoip:256m mozilla:8m fontconfig:8m mesa_shader_cache:16m; do
    echo "--tmpfs /cache/${cache%:*}:rw,nosuid,nodev,size=${cache#*:},uid=1000,gid=1000"
  done) \
  --mount "type=bind,src=$PWD/recognition_worker,dst=/app/recognition_worker,readonly" \
  --mount "type=bind,src=$PWD/tools,dst=/app/tools,readonly" \
  --mount "type=bind,src=$PWD/tests,dst=/app/tests,readonly" \
  --mount "type=bind,src=$PWD/libs,dst=/probe/libs,readonly" \
  --workdir /app --entrypoint /app/.venv/bin/python "$@"
