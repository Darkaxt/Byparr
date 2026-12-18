"""Synthetic EPUB qualification; Docker host, isolated candidate only."""

import argparse
import io
import json
import runpy
import socket
import subprocess
from http.client import HTTPConnection
from urllib.parse import urlsplit
import uuid
from time import monotonic, sleep
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request
from zipfile import ZipFile

kit = runpy.run_path(str(Path(__file__).with_name('driver.py')))


class Strict(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


http = kit['build_opener'](kit['ProxyHandler']({}), Strict())


def post(api, payload):
    request = Request(api+'/v1/epub', json.dumps(payload).encode(), {'Content-Type':'application/json'})
    try:
        response = http.open(request, timeout=90)
    except HTTPError as error:
        response = error
    with response:
        return response.status, response.headers, response.read((32 << 20) + 1)


def counts(container, origin):
    probe = ('import sys,urllib.request as u; '
             'print(u.build_opener(u.ProxyHandler({})).open(sys.argv[1],timeout=5).read(65536).decode())')
    return json.loads(subprocess.check_output(['docker','exec',container,'/app/.venv/bin/python','-I','-B','-c',probe,origin+'/counts'],timeout=10))


def await_state(api, uid, state):
    until = monotonic() + 10
    while monotonic() < until:
        code, reply, _ = kit['call'](api+'/queue/'+uid)
        if code == 200 and reply.get('state') == state:
            return
        sleep(0.1)
    raise SystemExit('Missing queue state: '+state)


def reader_case(api, origin, container, disconnect):
    # Direct HTTP to the isolated container; a buffering proxy invalidates this test.
    target = urlsplit(api)
    if target.scheme != 'http' or not target.hostname:
        raise SystemExit('Use the isolated HTTP listener directly')
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    conn = HTTPConnection(target.hostname, target.port, timeout=90)
    try:
        conn.connect()
        if conn.sock is None:
            raise SystemExit('No test socket')
        conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32768)
        payload = {'url': origin+'/book/large/title.html', 'requestId':first}
        conn.request('POST','/v1/epub',json.dumps(payload),{'Content-Type':'application/json'})
        await_state(api,first,'active')
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(post, api, {'url':origin+'/book/inline/title.html','requestId':second})
            await_state(api,second,'queued')
            with conn.getresponse() as response:
                expected = int(response.getheader('Content-Length') or 0)
                if response.status != 200 or response.getheader('X-Request-ID') != first or expected <= 30 << 20 or len(response.read(1024)) != 1024:
                    raise SystemExit('Missing large stream start')
                started = monotonic()
                if kit['call'](api+'/queue/'+first)[0] != 404:
                    raise SystemExit('Sender retained admission')
                if disconnect:
                    response.close()
                    conn.close()
                status, headers, body = job.result(timeout=25)
                if status != 200 or headers.get('X-Request-ID') != second or not body.startswith(b'PK'):
                    raise SystemExit('Queued successor failed')
                if not kit['idle'](api,container,second):
                    raise SystemExit('Successor retained admission')
                limit = started + (25 if disconnect else 40)
                probe = 'import pathlib,tempfile,sys; sys.exit(int(any(pathlib.Path(tempfile.gettempdir()).glob("epub-*"))))'
                while subprocess.run(['docker','exec',container,'/app/.venv/bin/python','-B','-c',probe],timeout=5).returncode:
                    if monotonic() >= limit:
                        raise SystemExit('Staged file not released')
                    sleep(0.25)
                elapsed = monotonic()-started
                if not disconnect:
                    received = 1024
                    try:
                        while chunk := response.read(65536):
                            received += len(chunk)
                    except ConnectionResetError:
                        pass
                    if received >= expected or elapsed < 28:
                        raise SystemExit('Did not observe a stalled incomplete response')
                print('disconnect' if disconnect else 'stalled', 'successor and cleanup verified, seconds:', round(elapsed,2), flush=True)
    finally:
        conn.close()


def check(api, origin, container):
    if not kit['idle'](api, container):
        raise SystemExit('Not idle before delivery')
    failed = []
    for case, expected in [('inline',200), ('attachment',200), ('partial',502), ('short',502),
                           ('challenge',502), ('cross',502), ('oversize',413), ('timeout',408), ('large',200)]:
        before = counts(container, origin)
        start = monotonic()
        uid = str(uuid.uuid4())
        payload = {'url': origin+'/book/'+case+'/title.html', 'requestId':uid,
                   'maxTimeout':5000 if case == 'timeout' else 60000}
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(post, api, payload)
            if case in ('large', 'oversize'):
                samples = []
                while not samples or not job.done():
                    rows = subprocess.check_output(['docker','top',container,'-eo','pid,rss'], text=True, timeout=10).splitlines()[1:]
                    samples.append(sum(int(line.split()[1]) for line in rows))
                    wait([job], timeout=0.15)
                print(case, 'sampled peak summed RSS KiB:', max(samples), 'samples:',len(samples), flush=True)
            status, headers, body = job.result()
        elapsed = monotonic() - start
        # Request-scoped teardown starts after the last response byte.
        sent = monotonic()
        while not kit['idle'](api, container, uid):
            remaining = 10 - (monotonic() - sent)
            if remaining <= 0:
                raise SystemExit('Not idle after '+case)
            sleep(min(0.25, remaining))
        print(case, 'observed release lag seconds:', round(monotonic()-sent, 3), flush=True)
        after = counts(container, origin)
        hits = [after.get(key,0) - before.get(key,0) for key in ('book/'+case+'/title.html','dl/'+case)]
        print(case, 'edition/file requests:', hits, 'bytes:', len(body), 'seconds:', round(elapsed,2), flush=True)
        ok = hits == [1,1] and status == expected and headers.get('X-Request-ID') == uid and not headers.get('Set-Cookie')
        if case == 'large':
            ok &= (30 << 20) < len(body) <= (32 << 20)
        if ok and status == 200:
            ok = headers.get_content_type() == 'application/epub+zip' and headers.get('Content-Length') == str(len(body))
            with ZipFile(io.BytesIO(body)) as archive:
                ok &= archive.testzip() is None and b'Fixture' in archive.read('book.opf')
        elif ok:
            ok = json.loads(body) == {'detail':{502:'Invalid EPUB transfer',413:'EPUB too large',408:'EPUB transfer timed out'}[expected]}
        print(case, status, 'ok' if ok else 'unexpected', flush=True)
        subprocess.run(['docker','exec',container,'/app/.venv/bin/python','-B','-c',
                        'import pathlib,tempfile,sys; sys.exit(int(any(pathlib.Path(tempfile.gettempdir()).glob("epub-*"))))'], check=True, timeout=10)
        if not ok:
            failed.append(case)
    if failed:
        raise SystemExit('Failed: '+', '.join(failed))
    reader_case(api, origin, container, disconnect=True)
    reader_case(api, origin, container, disconnect=False)
    print('PASS: 9 EPUB cases and 2 queued reader cases')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('api','origin','container'):
        parser.add_argument('--'+key, required=True)
    args = parser.parse_args()
    check(args.api.rstrip('/'), args.origin.rstrip('/'), args.container)
