"""
Report problems of the deployed service; print nothing when all is well.

One line per problem, keyed by its first word and dated, so a daily watch wakes
again while a problem lasts. The exit code is always 0: a failure to reach the
server is itself a reported problem. Finishes within a minute.
"""

# ruff: noqa: INP001, T201 - standalone operator script

import argparse
import os
import subprocess
import time

from remote_ct import run

PROBE = r"""
import base64, copy, json, re, subprocess, time, urllib.error, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
SITE = SITE_VALUE
API = "http://127.0.0.1:8191"
problems = []
def bad(key, text): problems.append(f"PROBLEM-{key} {text}")
def sh(*a): return subprocess.run(a, capture_output=True, text=True, timeout=40).stdout
def call(url, body=None, headers=None, timeout=45):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data, {"Content-Type": "application/json"} | (headers or {}))
    with urllib.request.urlopen(r, timeout=timeout) as f: return f.status, f.headers, f.read()
def container():
    x = json.loads(sh("docker", "inspect", "byparr"))[0]; s = x["State"]
    if s.get("Health", {}).get("Status") != "healthy": bad("container", "state " + s["Status"])
    if s["OOMKilled"]: bad("memory", "container was killed for memory")
    if x["RestartCount"]: bad("restarts", f"{x['RestartCount']} since {s['StartedAt'][:16]}")
    if x["Image"] not in open("/opt/byparr/compose.yaml").read(): bad("image", "running image differs from Compose")
    status = json.loads(call(API + "/ready", timeout=5)[2])
    if status["browser"]["queued"] >= status["browser"]["queueLimit"]: bad("queue", "browser queue full")
    log = subprocess.run(["docker", "logs", "--since", "24h", "byparr"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", timeout=40)
    if log.returncode: return bad("log", "could not be read")
    log = log.stdout
    done, failed = len(re.findall(r"\bDone ", log)), len(re.findall(r"\bFailed ", log))
    if done + failed >= 50 and failed > 0.25 * (done + failed): bad("failures", f"{failed} of {done + failed} requests failed in 24 hours")
    if "Traceback" in log: bad("errors", f"{log.count('Traceback')} unexpected errors in the log in 24 hours")
def prowlarr():
    key = {"X-Api-Key": ET.fromstring(sh("docker", "exec", "prowlarr", "cat", "/config/config.xml")).findtext("ApiKey")}
    base = "http://127.0.0.1:9696/api/v1/indexerproxy"
    proxy = next(p for p in json.loads(call(base, headers=key, timeout=10)[2]) if p["implementation"] == "FlareSolverr")
    call(base + "/test", proxy, key)
def relay():
    status, headers, body = call(API + "/v1/relay", {"url": SITE, "maxTimeout": 43000})
    if headers["X-Relay-Status"] != "200" or len(body) < 2000: bad("relay", f"site answered {headers['X-Relay-Status']} with {len(body)} bytes")
def guard(check):
    try: check()
    except urllib.error.HTTPError as e: bad(check.__name__, f"HTTP {e.code}")
    except Exception as e: bad(check.__name__, type(e).__name__)
with ThreadPoolExecutor(3) as pool: list(pool.map(guard, (container, prowlarr, relay)))
print("\n".join(problems + ["checked"]))
"""


def main() -> None:
    """Print one dated line per problem."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.getenv("BYPARR_PROXMOX_HOST", ""))
    parser.add_argument("--site", required=True, help="A challenged page to relay")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    os.environ["BYPARR_PROXMOX_HOST"] = args.host
    today = time.strftime("%Y-%m-%d")
    try:
        result = run(
            PROBE.replace("SITE_VALUE", repr(args.site)), capture=True, timeout=55
        )
        lines = result.stdout.strip().splitlines()
        # The probe prints "checked" last: without it, silence proves nothing.
        if result.returncode or lines[-1:] != ["checked"]:
            lines.append(f"PROBLEM-check did not complete, exit {result.returncode}")
    except subprocess.TimeoutExpired:
        lines = ["PROBLEM-check did not finish within 55 seconds"]
    except (OSError, RuntimeError, ValueError) as error:
        lines = [f"PROBLEM-check could not start: {type(error).__name__}"]
    for line in lines:
        if line.startswith("PROBLEM-"):
            print(line, today)
        elif args.verbose:
            print(line)


if __name__ == "__main__":
    main()
