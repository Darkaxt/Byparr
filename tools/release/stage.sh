#!/bin/sh
# usage: stage.sh REVISION PACKAGES   (on the workstation, in the repository)
# Copies the committed source, its verified wheels and the test packages from the
# site-packages folder PACKAGES to /opt/byparr-build on the server. The staged
# folder names its own revision, so nothing can be built under another one.
set -e
sha=$(git rev-parse --verify "$1^{commit}")
packages=$2
work=$(mktemp -d)
trap 'rm -r "$work"' EXIT
mkdir "$work/build" "$work/build/libs"
# Files between the steps, not pipes: a failed writer must stop the script.
git archive -o "$work/source.tar" "$sha" src recognition_worker tests tools runtime main.py Dockerfile.custom uv.lock
tar xf "$work/source.tar" -C "$work/build"
(cd "$work/build" && python -B tools/stage_cleaner.py . > /dev/null)
(cd "$work/build" && python -B tools/http_wheels.py http-wheels --arch amd64 > /dev/null)
(cd "$packages" && tar cf "$work/libs.tar" --exclude=__pycache__ ./*pytest* py.py pluggy* iniconfig* xdist execnet* httpx2* httpcore2* truststore* packaging* pygments*)
tar xf "$work/libs.tar" -C "$work/build/libs"
printf '%s\n' "$sha" > "$work/build/REVISION"
tar cf "$work/build.tar" -C "$work/build" .
ssh -o BatchMode=yes "root@$BYPARR_PROXMOX_HOST" "pct exec ${BYPARR_CT_ID:-120} -- sh -c 'set -e; rm -rf /opt/byparr-build; mkdir /opt/byparr-build; cd /opt/byparr-build; tar x --no-same-owner; chmod -R a+rX .; cat REVISION'" < "$work/build.tar"
