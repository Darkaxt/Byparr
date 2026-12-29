"""
Switch production to the image that qualify.sh passed; go back if it fails.

Runs on the server. Waits for an idle service, keeps the old Compose file as the
rollback and prints every changed limit or setting. Exit 1: production is as it
was. Exit 2: the old version could not be restored either and needs attention.
"""

# ruff: noqa: INP001, T201, S603, S607, D103, ANN002 - standalone operator script

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ACTIVE = Path("/opt/byparr/compose.yaml")
BUILD = Path("/opt/byparr-build")
STOP_GRACE_PERIOD = "165s"
SAME = [
    "NanoCpus",
    "Memory",
    "MemorySwap",
    "PidsLimit",
    "ReadonlyRootfs",
    "RestartPolicy",
    "PortBindings",
    "Tmpfs",
    "CapDrop",
    "SecurityOpt",
    "Dns",
    "ShmSize",
    "LogConfig",
]


def docker(*args):
    done = subprocess.run(["docker", *args], check=True, capture_output=True, text=True)
    return done.stdout.strip()


def ready():
    with (
        contextlib.suppress(OSError, ValueError),
        urllib.request.urlopen("http://127.0.0.1:8191/ready", timeout=3) as reply,
    ):
        return json.load(reply)
    return None


def idle():
    """Check every queue, and open streams, which outlive their browser slot."""
    status = ready()
    required = ("browser", "http", "relay")
    if not status or not all(part in status for part in required):
        return False
    parts = (*required, "recognition") if "recognition" in status else required
    if any(
        status[part].get(count)
        for part in parts
        for count in ("active", "queued", "solving")
    ):
        return False
    # Local port 8191 in state ESTABLISHED: somebody still receives a file.
    sockets = docker("exec", "byparr", "cat", "/proc/net/tcp").splitlines()[1:]
    return not any(
        row[1].endswith(":1FFF") and row[3] == "01" for row in map(str.split, sockets)
    )


def inspect():
    return json.loads(docker("inspect", "byparr"))[0]


def replace(text):
    """Swap the whole file at once; a reader never sees a part of it."""
    draft = ACTIVE.with_suffix(".new")
    with draft.open("w") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    draft.chmod(ACTIVE.stat().st_mode)
    draft.replace(ACTIVE)


def start(image):
    # A request can still arrive after the idle check. The stopping service takes
    # no new ones and gets six minutes for those it has. Normally that is seconds.
    docker(
        *("compose", "-f", str(ACTIVE), "up", "-d", "--pull", "never"),
        *("--timeout", "360"),
    )
    for _ in range(60):
        state = inspect()
        health = state["State"].get("Health", {}).get("Status")
        if state["Image"] == image and health == "healthy" and ready():
            return
        time.sleep(1)
    message = "not healthy within a minute"
    raise RuntimeError(message)


def restore(text, image, cause):
    """Put the old version back and prove it, whatever stopped the swap."""
    for name in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(name, signal.SIG_IGN)
    try:
        replace(text)
        start(image)
    except Exception as error:
        print(f"RESTORE FAILED {error!r} after {cause!r}: needs attention", flush=True)
        sys.exit(2)
    sys.exit(f"FAILED {cause!r}; the old version is back and healthy")


def wait_until_idle():
    streak = 0
    for _ in range(240):  # two idle readings in a row, so nobody is cut off
        streak = streak + 1 if idle() else 0
        if streak > 1:
            return
        time.sleep(0.5)
    sys.exit("Busy for two minutes; nothing changed")


def main():
    revision, image = (BUILD / "QUALIFIED").read_text().split()
    if revision != (BUILD / "REVISION").read_text().strip():
        sys.exit("The staged source is not the qualified one; nothing changed")
    if docker("image", "inspect", image, "--format", "{{.Id}}") != image:
        sys.exit("The qualified image is gone; nothing changed")
    sha = revision[:7]
    old, before = inspect(), ACTIVE.read_text()
    after = before.replace(old["Image"], image)
    after, versions = re.subn(
        r"(\n      VERSION: ).*", rf"\g<1>custom-post-relay-{sha}", after
    )
    after, labels = re.subn(
        r"(io\.darkaxt\.byparr\.source: ).*", rf'\g<1>"git:{sha}"', after
    )
    if re.search(r"(?m)^    stop_grace_period:", after):
        after = re.sub(
            r"(?m)^(    stop_grace_period: ).*",
            rf"\g<1>{STOP_GRACE_PERIOD}",
            after,
            count=1,
        )
    else:
        after = re.sub(
            r"(?m)^(    image: .*\n)",
            rf"\g<1>    stop_grace_period: {STOP_GRACE_PERIOD}\n",
            after,
            count=1,
        )
    if old["Image"] not in before or (versions, labels) != (1, 1):
        sys.exit("Compose does not match the running service; nothing changed")
    wait_until_idle()
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    backup = ACTIVE.with_name(f"compose.rollback-pre-{sha}-{stamp}.yaml")
    backup.write_text(before)
    for name in (signal.SIGTERM, signal.SIGHUP):  # a lost connection, too
        signal.signal(name, signal.default_int_handler)
    try:
        replace(after)
        start(image)
    except BaseException as cause:
        restore(before, old["Image"], cause)
    new = inspect()
    changed = [k for k in SAME if new["HostConfig"][k] != old["HostConfig"][k]]
    settings = set(new["Config"]["Env"]) ^ set(old["Config"]["Env"])
    names = sorted({entry.partition("=")[0] for entry in settings})
    print("changed limits", changed, "changed settings", names)
    print("healthy", image, "rollback", backup.name)


if __name__ == "__main__":
    main()
