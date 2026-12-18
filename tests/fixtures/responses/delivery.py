"""Synthetic EPUB qualification; Docker host, isolated candidate only."""

import argparse
import io
import json
import runpy
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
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
        return response.status, response.headers, response.read(65536)


def check(api, origin, container):
    if not kit['idle'](api, container):
        raise SystemExit('Not idle before delivery')
    failed = []
    for case, expected in [('inline',200), ('attachment',200), ('partial',502), ('short',502),
                           ('challenge',502), ('cross',502), ('oversize',413), ('timeout',408)]:
        uid = str(uuid.uuid4())
        payload = {'url': origin+'/book/'+case+'/title.html', 'requestId':uid,
                   'maxTimeout':5000 if case == 'timeout' else 60000}
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(post, api, payload)
            if case == 'oversize':
                samples = []
                while not job.done():
                    rows = subprocess.check_output(['docker','top',container,'-eo','pid,rss'], text=True, timeout=10).splitlines()[1:]
                    samples.append(sum(int(line.split()[1]) for line in rows))
                print('sampled peak summed RSS KiB:', max(samples), 'samples:',len(samples), flush=True)
            status, headers, body = job.result()
        ok = status == expected and headers.get('X-Request-ID') == uid and not headers.get('Set-Cookie')
        if ok and status == 200:
            ok = headers.get_content_type() == 'application/epub+zip' and headers.get('Content-Length') == str(len(body))
            with ZipFile(io.BytesIO(body)) as archive:
                ok &= archive.testzip() is None and b'Fixture' in archive.read('book.opf')
        elif ok:
            ok = json.loads(body) == {'detail':{502:'Invalid EPUB transfer',413:'EPUB too large',408:'EPUB transfer timed out'}[expected]}
        print(case, status, 'ok' if ok else 'unexpected', flush=True)
        if not kit['idle'](api, container, uid):
            raise SystemExit('Not idle after '+case)
        subprocess.run(['docker','exec',container,'/app/.venv/bin/python','-B','-c',
                        'import pathlib,tempfile,sys; sys.exit(int(any(pathlib.Path(tempfile.gettempdir()).glob("epub-*"))))'], check=True, timeout=10)
        if not ok:
            failed.append(case)
    if failed:
        raise SystemExit('Failed: '+', '.join(failed))
    print('PASS: 8 EPUB cases')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('api','origin','container'):
        parser.add_argument('--'+key, required=True)
    args = parser.parse_args()
    check(args.api.rstrip('/'), args.origin.rstrip('/'), args.container)
