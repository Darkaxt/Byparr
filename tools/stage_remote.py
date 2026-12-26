"""Transfer sources, fixtures and the verified wheel for the offline image."""

import base64
import os
from pathlib import Path

from http_wheels import verified_wheels
from remote_ct import run
from stage_cleaner import NAME, verified_wheel

# ruff: noqa: INP001 - standalone operator script

root = Path(__file__).resolve().parents[1]
paths = [
    root / "main.py",
    *sorted((root / "src").glob("*.py")),
    *sorted((root / "tests").glob("*integration.py")),
    root / "Dockerfile.custom",
    root / "uv.lock",
    root / "tools/http_wheels.py",
    root / "compose.custom.yaml",
    *sorted((root / "runtime").glob("patch_*.py")),
]
packet = {
    p.relative_to(root).as_posix(): base64.b64encode(p.read_bytes()).decode()
    for p in paths
}
packet[NAME] = base64.b64encode(verified_wheel()).decode()
packet.update({f"http-wheels/{name}": base64.b64encode(data).decode()
               for name, data in verified_wheels(root / "uv.lock", os.getenv("BYPARR_TARGET_ARCH", "amd64")).items()})
source = """
import base64, json, pathlib, subprocess, hashlib
root=pathlib.Path('/opt/byparr-custom')
root.mkdir(exist_ok=True)
existing=subprocess.run(['docker','inspect','byparr-custom'],capture_output=True,text=True)
if existing.returncode==0:
    instance=json.loads(existing.stdout)[0]
    assert instance['Config']['Labels']['io.darkaxt.byparr.task']=='post-fork'
    assert not instance['State']['Running'], 'Stop the test instance before staging'
baseline=root/'production-baseline.json'
if not baseline.exists():
    containers=json.loads(subprocess.check_output(['docker','inspect','byparr','prowlarr']))
    snapshot={c['Name']: {'id':c['Id'],'image':c['Image'],'startedAt':c['State']['StartedAt'],'restartCount':c['RestartCount']} for c in containers}
    snapshot['composeSha256']=hashlib.sha256(pathlib.Path('/opt/byparr/compose.yaml').read_bytes()).hexdigest()
    snapshot['serveSha256']=hashlib.sha256(subprocess.check_output(['tailscale','serve','status','--json'])).hexdigest()
    baseline.write_text(json.dumps(snapshot,indent=2)+'\\n')
for name, content in PACKET.items():
    path=root/name
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_bytes(base64.b64decode(content))
    path.chmod(0o644)
print('Transferred',len(PACKET),'source/fixture files,',sum(len(base64.b64decode(v)) for v in PACKET.values()),'bytes')
""".replace("PACKET", repr(packet))
raise SystemExit(run(source).returncode)
