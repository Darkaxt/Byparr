"""
Switch production to a qualified image, on the server; go back if it fails.

usage: swap.py SHA. Waits for an idle service, keeps the old Compose file as the
rollback and prints every changed limit or setting.
"""

# ruff: noqa: INP001, T201, S603, S607, D103, ANN002 - standalone operator script

import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ACTIVE = Path("/opt/byparr/compose.yaml")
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
    try:
        with urllib.request.urlopen("http://127.0.0.1:8191/ready", timeout=3) as reply:
            return json.load(reply)
    except Exception:
        return None


def idle():
    """Check every queue, and open streams, which outlive their browser slot."""
    status = ready()
    if not status or any(
        status[part][count]
        for part in ("browser", "http", "relay")
        for count in ("active", "queued", "solving")
        if count in status[part]
    ):
        return False
    # Local port 8191 in state ESTABLISHED: somebody still receives a file.
    sockets = docker("exec", "byparr", "cat", "/proc/net/tcp").splitlines()[1:]
    return not any(
        row[1].endswith(":1FFF") and row[3] == "01" for row in map(str.split, sockets)
    )


def inspect():
    return json.loads(docker("inspect", "byparr"))[0]


def start(image):
    docker("compose", "-f", str(ACTIVE), "up", "-d", "--pull", "never")
    for _ in range(60):
        state = inspect()
        health = state["State"].get("Health", {}).get("Status")
        if state["Image"] == image and health == "healthy" and ready():
            return True
        time.sleep(1)
    return False


def main(sha):
    old, before = inspect(), ACTIVE.read_text()
    image = docker(
        "image", "inspect", f"local/byparr-post:cand-{sha}", "--format", "{{.Id}}"
    )
    after = before.replace(old["Image"], image)
    after, versions = re.subn(
        r"(\n      VERSION: ).*", rf"\g<1>custom-post-relay-{sha}", after
    )
    after, labels = re.subn(
        r"(io\.darkaxt\.byparr\.source: ).*", rf'\g<1>"git:{sha}"', after
    )
    if old["Image"] not in before or (versions, labels) != (1, 1):
        sys.exit("Compose does not match the running service; nothing changed")
    streak = 0
    for _ in range(240):  # two idle readings in a row, so nobody is cut off
        streak = streak + 1 if idle() else 0
        if streak > 1:
            break
        time.sleep(0.5)
    else:
        sys.exit("Busy for two minutes; nothing changed")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    backup = ACTIVE.with_name(f"compose.rollback-pre-{sha}-{stamp}.yaml")
    backup.write_text(before)
    ACTIVE.write_text(after)
    try:
        healthy = start(image)
    except Exception:
        healthy = False
    if not healthy:
        ACTIVE.write_text(before)
        sys.exit(f"FAILED, rolled back; old version healthy: {start(old['Image'])}")
    new = inspect()
    changed = [k for k in SAME if new["HostConfig"][k] != old["HostConfig"][k]]
    settings = set(new["Config"]["Env"]) ^ set(old["Config"]["Env"])
    names = sorted({entry.partition("=")[0] for entry in settings})
    print("changed limits", changed, "changed settings", names)
    print("healthy", image, "rollback", backup.name)


main(sys.argv[1])
