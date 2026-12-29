#!/bin/sh
# usage: stage.sh REVISION PACKAGES [OUT_DIR]   (on the workstation, in the repository)
# Copies the committed source, its verified wheels and the test packages from the
# site-packages folder PACKAGES to /opt/byparr-build on the server (or OUT_DIR when
# given, without ssh). The staged folder names its own revision, so nothing can be
# built under another one.
set -e
sha=$(git rev-parse --verify "$1^{commit}")
packages=$2
out_dir=${3:-}
work=$(mktemp -d)
trap 'rm -r "$work"' EXIT
mkdir "$work/build" "$work/build/libs"
# Files between the steps, not pipes: a failed writer must stop the script.
git archive -o "$work/source.tar" "$sha" \
  src recognition_worker tests tools runtime main.py \
  Dockerfile.custom Dockerfile.recognition compose.recognition.yaml uv.lock
tar xf "$work/source.tar" -C "$work/build"
(cd "$work/build" && python -B tools/stage_cleaner.py . > /dev/null)
(cd "$work/build" && python -B tools/http_wheels.py http-wheels --arch amd64 > /dev/null)
if [ -f "$work/build/recognition_worker/uv.lock" ]; then
  mkdir -p "$work/build/recognition-wheels"
  uv export --quiet --locked --no-dev --no-emit-project \
    --project "$work/build/recognition_worker" \
    --format requirements-txt \
    -o "$work/build/recognition-wheels/requirements.txt" > /dev/null
  PIP_DISABLE_PIP_VERSION_CHECK=1 python -m pip download \
    --no-deps \
    --only-binary=:all: \
    --platform manylinux_2_17_x86_64 \
    --platform manylinux2014_x86_64 \
    --platform manylinux_2_28_x86_64 \
    --python-version 3.14 \
    --implementation cp \
    --abi cp314 \
    --require-hashes \
    -r "$work/build/recognition-wheels/requirements.txt" \
    -d "$work/build/recognition-wheels" > /dev/null
fi
(cd "$packages" && tar cf "$work/libs.tar" --exclude=__pycache__ ./*pytest* py.py pluggy* iniconfig* xdist execnet* httpx2* httpcore2* truststore* packaging* pygments*)
tar xf "$work/libs.tar" -C "$work/build/libs"
printf '%s\n' "$sha" > "$work/build/REVISION"
if [ -n "$out_dir" ]; then
  if [ -e "$out_dir" ] && [ ! -d "$out_dir" ]; then
    echo "stage.sh: output path exists and is not a directory: $out_dir" >&2
    exit 2
  fi
  if [ -d "$out_dir" ] && [ -n "$(ls -A "$out_dir")" ]; then
    echo "stage.sh: output directory is not empty: $out_dir" >&2
    exit 2
  fi
  mkdir -p "$out_dir"
  tar cf "$work/build.tar" -C "$work/build" .
  tar xf "$work/build.tar" -C "$out_dir"
  cat "$out_dir/REVISION"
  exit 0
fi
tar cf "$work/build.tar" -C "$work/build" .
ssh -o BatchMode=yes "root@$BYPARR_PROXMOX_HOST" "pct exec ${BYPARR_CT_ID:-120} -- sh -c 'set -e; rm -rf /opt/byparr-build; mkdir /opt/byparr-build; cd /opt/byparr-build; tar x --no-same-owner; chmod -R a+rX .; cat REVISION'" < "$work/build.tar"
