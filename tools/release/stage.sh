#!/bin/sh
# usage: stage.sh SHA PACKAGES   (on the workstation, in the repository)
# Copies the committed source, its verified wheels and the test packages from the
# site-packages folder PACKAGES to /opt/byparr-build on the server.
set -e
sha=$1; packages=$2
work=$(mktemp -d)
trap 'rm -r "$work"' EXIT
git archive "$sha" src tests tools runtime main.py Dockerfile.custom uv.lock | tar x -C "$work"
(cd "$work" && python -B tools/stage_cleaner.py . && python -B tools/http_wheels.py http-wheels --arch amd64) > /dev/null
mkdir "$work/libs"
(cd "$packages" && tar c --exclude=__pycache__ ./*pytest* pluggy* iniconfig* xdist execnet* httpx2* httpcore2* truststore* packaging* pygments*) | tar x -C "$work/libs"
tar c -C "$work" . | ssh -o BatchMode=yes "root@$BYPARR_PROXMOX_HOST" "pct exec ${BYPARR_CT_ID:-120} -- sh -c 'rm -rf /opt/byparr-build && mkdir /opt/byparr-build && cd /opt/byparr-build && tar x --no-same-owner && chmod -R a+rX .'"
