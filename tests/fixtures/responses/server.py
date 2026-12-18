"""Synthetic documents and Torznab responses for an isolated test network."""

import argparse
import io
import json
import zipfile
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

NOTICE = 'Wait a moment, checking your browser ...'
PAGES = {
    'ordinary': '<p>Fixture ready</p>',
    'notice': NOTICE,
    'strong': 'Wait a <strong>moment</strong>, checking your browser ...',
    'em': 'Wait a moment, <em>check</em>ing your browser ...',
    'q': f'<article><q>{NOTICE}</q></article>',
    'blockquote': f'<article><blockquote>{NOTICE}</blockquote></article>',
}
CAPS = b'''<caps><server title="Fixture"/><limits max="100" default="100"/>
<searching><search available="yes" supportedParams="q"/></searching>
<categories><category id="7000" name="Books"/></categories></caps>'''


def pdf():
    data = bytearray(b'%PDF-1.4\n')
    offsets = []
    for i, body in enumerate([
        '<< /Type /Catalog /Pages 2 0 R >>',
        '<< /Type /Pages /Count 1 /Kids [3 0 R] >>',
        '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << >> >>',
    ], 1):
        offsets.append(len(data))
        data.extend(f'{i} 0 obj\n{body}\nendobj\n'.encode())
    start = len(data)
    data.extend(b'xref\n0 4\n0000000000 65535 f \n')
    for offset in offsets:
        data.extend(f'{offset:010d} 00000 n \n'.encode())
    data.extend(f'trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n'.encode())
    return bytes(data)


COUNTS = Counter()


def epub(*, large=False):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        archive.writestr('mimetype', 'application/epub+zip')
        archive.writestr('META-INF/container.xml', '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0"><rootfiles><rootfile full-path="book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        archive.writestr('book.opf', '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Fixture</dc:title><dc:identifier id="id">fixture</dc:identifier><dc:language>en</dc:language></metadata><manifest><item id="p" href="p.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="p"/></spine></package>')
        with archive.open('p.xhtml', 'w') as page:
            page.write(b'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Fixture</title></head><body>Fixture')
            if large:
                for _ in range(480):
                    page.write(b' ' * 65536)
            page.write(b'</body></html>')
    return stream.getvalue()


class FixtureServer(ThreadingHTTPServer):
    mode: Path
    origin: str


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # Never log query strings, headers or keys.

    def reply(self, body, mime='text/html', status=200, **headers):
        self.send_response_only(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        for name, value in headers.items():
            self.send_header(name.replace('_', '-'), value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        case = url.path.strip('/')
        if case == 'counts':
            self.reply(json.dumps(COUNTS).encode(), 'application/json')
            return
        COUNTS[case] += 1
        if case.startswith('book/') and case.endswith('/title.html'):
            name = case.split('/')[1]
            if not name.isalpha():
                self.reply(b'', status=404)
                return
            self.reply(f'<a class="dlButton" href="/reader">Read</a><a class="dlButton addDownloadedBook" href="/dl/{name}">Get</a>'.encode())
        elif case.startswith('dl/'):
            self.transfer(case[3:])
        elif case in PAGES:
            self.reply(f'<html><body>{PAGES[case]}</body></html>'.encode())
        elif case == 'redirect':
            self.reply(b'', status=302, Location='/ordinary')
        elif case == 'pdf':
            self.reply(pdf(), 'application/pdf')
        elif case == 'octet':
            self.reply(b'\x00fixture', 'application/octet-stream')
        elif case == 'epub':
            self.reply(epub(), 'application/epub+zip')
        elif case in ('api', 'feed/api', 'feed'):
            self.feed(parse_qs(url.query))
        else:
            self.reply(b'', status=404)

    def transfer(self, name):
        data = epub(large=name == 'large')
        if name in ('inline', 'large'):
            self.reply(data, 'application/epub+zip')
        elif name == 'attachment':
            self.reply(data, 'application/octet-stream', Content_Disposition='attachment; filename="ignore.epub"')
        elif name == 'partial':
            self.reply(data, 'application/epub+zip', 206, Content_Range=f'bytes 0-{len(data)-1}/{len(data)+1}')
        elif name == 'challenge':
            self.reply(NOTICE.encode())
        elif name == 'cross':
            self.reply(b'', status=302, Location='https://other.invalid/file')
        elif name in ('oversize', 'timeout', 'short'):
            self.send_response_only(200)
            self.send_header('Content-Type', 'application/epub+zip')
            self.send_header('Content-Length', str((32 << 20)+1 if name == 'oversize' else len(data)+1))
            self.end_headers()
            self.wfile.write(data)
            if name == 'timeout':
                self.connection.settimeout(15)
                try:
                    self.connection.recv(1)
                except OSError:
                    pass
        else:
            self.reply(b'', status=404)

    def do_POST(self):
        if self.path != '/post' or not 0 < int(self.headers.get('Content-Length', 0)) <= 256:
            self.reply(b'', status=400)
            return
        payload = self.rfile.read(int(self.headers['Content-Length']))
        if payload != b'{"fixture":true}':
            self.reply(b'', status=422)
            return
        self.reply(json.dumps({'received': True}).encode(), 'application/json')

    def feed(self, query):
        if query.get('t') == ['caps']:
            self.reply(CAPS, 'application/xml')
            return
        if not isinstance(self.server, FixtureServer):
            raise TypeError('Expected FixtureServer')
        mode = self.server.mode.read_text(encoding='ascii').strip()
        if mode not in ('setup', 'fail', 'recover'):
            self.reply(b'', status=500)
            return
        browser = self.headers.get('Sec-Fetch-Mode') == 'navigate' or 'Firefox/' in self.headers.get('User-Agent', '')
        retried = 'fixture_pass=yes' in self.headers.get('Cookie', '')
        if mode != 'setup' and not retried:
            if browser:
                print(mode, 'browser-document', flush=True)
                if mode == 'fail':
                    self.reply(f'<body>{NOTICE}</body>'.encode())
                else:
                    self.reply(PAGES['ordinary'].encode(), Set_Cookie='fixture_pass=yes; Path=/; HttpOnly')
            else:
                print(mode, 'native-trigger', flush=True)
                self.reply(b'<title>Just a moment...</title>', status=503, Server='cloudflare')
            return
        print(mode, 'native-feed', flush=True)
        link = self.server.origin + '/fixture.torrent'
        self.reply(f'''<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>
<title>Fixture</title><link>{self.server.origin}</link><description>Fixture</description>
<item><title>Fixture Recovery Book</title><guid isPermaLink="false">fixture-{mode}</guid>
<link>{link}</link><pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate><category>7000</category>
<enclosure url="{link}" length="123456" type="application/x-bittorrent"/>
<torznab:attr name="category" value="7000"/><torznab:attr name="seeders" value="1"/>
<torznab:attr name="peers" value="1"/></item></channel></rss>'''.encode(), 'application/rss+xml')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8787)
    parser.add_argument('--mode', type=Path, required=True)
    parser.add_argument('--origin', required=True)
    args = parser.parse_args()
    with FixtureServer((args.bind, args.port), Handler) as server:
        server.origin = args.origin.rstrip('/')
        server.mode = args.mode
        server.serve_forever()
