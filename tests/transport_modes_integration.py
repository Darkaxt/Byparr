"""Real local HTTP/Firefox dispatch, using an explicitly offline test launcher."""

# ruff: noqa: D102, D103, ANN002, PLR2004, T201, PT018 - standalone fixture/operator conventions.

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

from starlette.testclient import TestClient

from main import app


class Fixture(BaseHTTPRequestHandler):
    records: ClassVar[list] = []

    def log_message(self, *_):
        pass

    def do_GET(self):
        agent = self.headers.get("User-Agent", "")
        self.records.append((self.path, agent, self.headers.get("Cookie")))
        if self.path == "/interstitial" and agent.startswith("Byparr-HTTP/"):
            status, media, data = 403, "text/html", b"<html>fixture interstitial</html>"
            extra = {
                "cf-mitigated": "challenge",
                "Set-Cookie": "http_only=fixture; Path=/",
            }
        elif self.path == "/denied":
            status, media, data, extra = 403, "application/json", b'{"denied":true}', {}
        else:
            status, media, data, extra = (
                200,
                "application/json",
                b'{"fixture":true}',
                {},
            )
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(data)))
        for key, value in extra.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with TestClient(app) as client:
            for transport in ("browser", "http", "auto"):
                result = client.post(
                    "/v1", json={"url": base + "/document", "transport": transport}
                )
                assert result.status_code == 200, result.text
                assert json.loads(result.json()["solution"]["response"]) == {
                    "fixture": True
                }
                print("PASS actual", transport, "document")
            result = client.post(
                "/v1", json={"url": base + "/interstitial", "transport": "auto"}
            )
            assert result.status_code == 200, result.text
            assert json.loads(result.json()["solution"]["response"]) == {
                "fixture": True
            }
            matches = [
                record for record in Fixture.records if record[0] == "/interstitial"
            ]
            assert len(matches) == 2, matches
            assert matches[0][1].startswith("Byparr-HTTP/") and not matches[1][
                1
            ].startswith("Byparr-HTTP/")
            assert not matches[1][2], "Do not transfer the HTTP jar into the browser"
            print("PASS actual auto fallback and isolated cookies")
            result = client.post(
                "/v1", json={"url": base + "/denied", "transport": "auto"}
            )
            assert result.json()["solution"]["status"] == 403
            assert len([r for r in Fixture.records if r[0] == "/denied"]) == 1
            print("PASS actual denial returns without browser fallback")
            legacy = client.post(
                "/v1",
                json={
                    "cmd": "request.get",
                    "url": base + "/legacy",
                    "maxTimeout": 60000,
                },
            )
            assert legacy.status_code == 200
            assert legacy.json()["solution"]["status"] == 200
            assert legacy.json()["solution"]["userAgent"]
            assert legacy.json()["solution"]["cookies"] == []
            print("PASS legacy FlareSolverr-shaped request")
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


if __name__ == "__main__":
    main()
