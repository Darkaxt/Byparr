"""Run only against a dedicated candidate and an isolated fixture origin."""

import argparse
import base64
import json
import subprocess
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

HTTP = build_opener(ProxyHandler({}))


def call(url, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(url, data, {'Content-Type': 'application/json'})
    try:
        response = HTTP.open(request, timeout=90)
    except HTTPError as error:
        response = error
    with response:
        return response.status, json.loads(response.read()), response.headers


def idle(api, container, request_id=None):
    code, state, _ = call(api + '/ready')
    free = code == 200 and state['browser']['active'] is False and state['browser']['queued'] == 0
    forgotten = request_id is None or call(api + '/queue/' + request_id)[0] == 404
    names = subprocess.check_output(['docker','top',container,'-eo','pid,comm'], text=True).splitlines()[1:]
    browsers = [name for name in names if any(s in name.lower() for s in ('firefox','camoufox','playwright','node','web content','chromium','browser'))]
    print('admission_free=', free, 'request_released=', forgotten, 'browser_processes=',len(browsers), flush=True)
    return free and forgotten and not browsers


BINARY_OUTCOMES = {
    (502, 'Unsupported binary response'): 'mime-guard',
    (502, 'Could not reach the target'): 'navigation-error',
    (408, 'Timed out while loading the page or solving the challenge'): 'navigation-timeout',
}


def check(api, origin, container):
    if not idle(api, container):
        raise SystemExit('Candidate not idle before qualification')
    # Exercise both guards even when the browser never yields an attachment.
    evidence = subprocess.check_output(
        ['docker', 'exec', '-i', '-w', '/app', container, '/app/.venv/bin/python', '-B', '-'],
        input=Path(__file__).with_name('guards.py').read_text(encoding='utf-8'),
        text=True, timeout=30,
    )
    for mime in ('application/octet-stream', 'application/epub+zip'):
        marker = 'handler verified: ' + mime
        if marker not in evidence.splitlines():
            raise SystemExit('Missing direct handler evidence for ' + mime)
        print(marker, flush=True)
    reached = 0
    failed = []
    for case in ('ordinary','notice','strong','em','q','blockquote','octet','epub','pdf','post','redirect'):
        uid = str(uuid.uuid4())
        payload = {'cmd':'request.get','requestId':uid,'maxTimeout':60000,'url':origin+'/'+case}
        if case == 'post':
            payload.update(cmd='request.post', headers={'Content-Type':'application/json'}, postData='{"fixture":true}')
        status, reply, headers = call(api+'/v1',payload)
        solution = reply.get('solution') or {}
        detail = reply.get('detail','')
        mime = solution.get('contentType','').split(';')[0]
        content = solution.get('response','')
        safe = {'Unresolved browser check', '', *(message for _, message in BINARY_OUTCOMES)}
        print(case, status, detail if isinstance(detail,str) and detail in safe else 'unexpected error', mime or headers.get_content_type(), flush=True)
        ok = headers.get('X-Request-ID') == uid
        if case in ('notice','strong','em'):
            ok &= status == 502 and detail == 'Unresolved browser check'
        elif case in ('octet','epub'):
            outcome = None
            if isinstance(status, int) and isinstance(detail, str):
                outcome = BINARY_OUTCOMES.get((status, detail))
            print(case, outcome or 'unexpected', flush=True)
            ok &= outcome is not None and not solution
            reached += int(outcome == 'mime-guard')
        else:
            ok &= status == 200 and reply.get('status') == 'ok' and solution.get('status') == 200
            if case == 'pdf':
                ok &= mime == 'application/pdf' and base64.b64decode(content).startswith(b'%PDF-')
            elif case == 'post':
                ok &= mime == 'application/json' and json.loads(content or 'null') == {'received':True}
            elif case in ('q','blockquote'):
                ok &= mime == 'text/html' and '<'+case+'>' in content and 'checking your browser' in content
            else:
                ok &= mime == 'text/html' and 'Fixture ready' in content
                if case == 'redirect':
                    ok &= solution.get('url') == origin + '/ordinary'
        if not idle(api,container,uid):
            raise SystemExit('Candidate did not release after '+case)
        if not ok:
            failed.append(case)
    if failed:
        raise SystemExit('Failed cases: '+', '.join(failed))
    print(f'PASS: 9 document cases; direct MIME checks 2/2; browser reached MIME guard {reached}/2; pre-handler outcomes {2-reached}/2')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--api', required=True)
    parser.add_argument('--origin', required=True)
    parser.add_argument('--container', required=True)
    args = parser.parse_args()
    check(args.api.rstrip('/'), args.origin.rstrip('/'), args.container)
