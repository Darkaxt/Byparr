"""Synthetic redirect/response fixtures; no browser, HTTP client or network."""

# ruff: noqa: PT009, PT027, D102, ANN002, ANN202, TRY003, FBT003 - standalone fixture/operator conventions.

import asyncio
from http.cookiejar import Cookie
from unittest import IsolatedAsyncioTestCase, TestCase

from src.http_policy import (
    MAX_COOKIE_RETURNS,
    Deadline,
    Disposition,
    ErrorKind,
    HTTPPolicyError,
    RedirectChain,
    format_response,
    parse_url,
    read_bounded,
    response_disposition,
    scoped_cookies,
)


class RedirectTests(TestCase):
    def chain(self, method="GET", body=None, headers=None, deadline=None):
        return RedirectChain(
            "https://example.test/first",
            method,
            headers or {},
            body,
            deadline or Deadline(30),
        )

    def assert_kind(self, kind, callback, *args):
        with self.assertRaises(HTTPPolicyError) as error:
            callback(*args)
        self.assertEqual(error.exception.kind, kind)
        return error.exception

    def test_long_chain_uses_one_deadline_not_a_hop_limit(self):
        chain = self.chain()
        for number in range(60):
            hop = chain.advance(302, f"/hop/{number}")
            self.assertEqual(hop.target.url, f"https://example.test/hop/{number}")
        self.assertIsNone(chain.advance(200, None))

    def test_relative_redirects_and_canonical_loop_detection(self):
        chain = self.chain()
        self.assertEqual(
            chain.advance(302, "/next?q=one%20two#ignore").target.url,
            "https://example.test/next?q=one%20two",
        )
        self.assert_kind(
            ErrorKind.REDIRECT_LOOP,
            chain.advance,
            301,
            "https://EXAMPLE.test:443/first#different",
        )

    def test_alternating_distinct_urls_exhaust_same_budget(self):
        now = [0.0]
        chain = self.chain(deadline=Deadline(5, clock=lambda: now[0]))
        now[0] = 4.5
        chain.advance(302, "/second")
        now[0] = 5.0
        self.assert_kind(ErrorKind.DEADLINE, chain.advance, 302, "/third")

    def test_post_redirect_semantics_and_same_url_get(self):
        for status in (301, 302, 303):
            with self.subTest(status=status):
                chain = self.chain(
                    "POST",
                    b"x=1",
                    {
                        "Content-Type": "application/x-www-form-urlencoded",
                        "content-encoding": "gzip",
                        "Accept": "text/html",
                    },
                )
                hop = chain.advance(status, "/first")
                self.assertEqual(
                    (hop.method, hop.body, dict(hop.headers)),
                    ("GET", None, {"Accept": "text/html"}),
                )
        for status in (307, 308):
            with self.subTest(status=status):
                chain = self.chain(
                    "POST",
                    b"x=1",
                    {"Content-Type": "application/x-www-form-urlencoded"},
                )
                hop = chain.advance(status, "/second")
                self.assertEqual(
                    (hop.method, hop.body, dict(hop.headers)),
                    (
                        "POST",
                        b"x=1",
                        {"Content-Type": "application/x-www-form-urlencoded"},
                    ),
                )
                self.assert_kind(
                    ErrorKind.CROSS_ORIGIN_POST,
                    chain.advance,
                    status,
                    "https://other.test/submit",
                )

    def test_cross_origin_does_not_forward_arbitrary_credentials(self):
        chain = self.chain(
            headers={
                "Authorization": "Bearer secret",
                "Cookie": "a=b",
                "X-Api-Key": "private",
                "Referer": "https://example.test/?secret=1",
                "Accept": "text/html",
            }
        )
        same = chain.advance(302, "/same")
        self.assertIn("Authorization", same.headers)
        different = chain.advance(302, "https://other.test/page")
        self.assertEqual(dict(different.headers), {"Accept": "text/html"})
        back = chain.advance(302, "https://example.test/back")
        self.assertNotIn("Authorization", back.headers)

    def test_rejects_malformed_and_credential_bearing_urls_without_leakage(self):
        for value in (
            "https://user:secret@example.test/",
            "https://example.test:0/",
            "https://example.test:/",
            "https://[::1]junk/",
            "http://127.1/",
            "http://[fe80::1%25eth0]/",
            "https://example.test/space here",
            "https://example.test/line\nbreak",
            "https://example.test\\@other.test/",
            "file:///etc/passwd",
            "https://%65xample.test/",
        ):
            with self.subTest(value=value):
                error = self.assert_kind(ErrorKind.INVALID_URL, parse_url, value)
                self.assertNotIn(value, str(error))
        for location in (
            None,
            "",
            " javascript:alert(1)",
            "https://user:secret@other.test/",
        ):
            self.assert_kind(
                ErrorKind.INVALID_REDIRECT, self.chain().advance, 302, location
            )
        self.assert_kind(
            ErrorKind.DOWNGRADE, self.chain().advance, 302, "http://example.test/next"
        )
        self.assertEqual(
            parse_url("https://[2001:db8::1]:443/a").url, "https://[2001:db8::1]/a"
        )

    def test_denial_and_rate_limit_are_not_redirects(self):
        for status in (401, 403, 429, 404, 500, 503):
            self.assertIsNone(
                self.chain().advance(status, "https://other.test/ignored")
            )

    def _cookie(
        self,
        name,
        value,
        *,
        domain="example.test",
        domain_specified=False,
        path="/",
        secure=False,
        expires=None,
    ):
        return Cookie(
            0,
            name,
            value,
            None,
            False,
            domain,
            domain_specified,
            domain.startswith("."),
            path,
            True,
            secure,
            expires,
            False,
            None,
            None,
            {},
        )

    def test_same_url_redirect_allowed_when_matching_cookies_change(self):
        chain = self.chain()
        jar = [self._cookie("sid", "one")]
        hop = chain.advance(307, "/first", cookies=jar, now=100.0)
        self.assertEqual(hop.target.url, "https://example.test/first")
        # Same cookie value again is a loop.
        error = self.assert_kind(
            ErrorKind.REDIRECT_LOOP,
            lambda: chain.advance(307, "/first", cookies=jar, now=100.0),
        )
        self.assertNotIn("one", str(error))

    def test_cookie_changing_returns_are_bounded(self):
        chain = self.chain()
        for step in range(MAX_COOKIE_RETURNS):
            hop = chain.advance(
                307,
                "/first",
                cookies=[self._cookie("sid", f"v{step}")],
                now=100.0,
            )
            self.assertEqual(hop.target.url, "https://example.test/first")
        self.assert_kind(
            ErrorKind.REDIRECT_LOOP,
            lambda: chain.advance(
                307,
                "/first",
                cookies=[self._cookie("sid", "overflow")],
                now=100.0,
            ),
        )

    def test_non_matching_cookies_do_not_bypass_loop_detection(self):
        cases = (
            ("other domain", self._cookie("sid", "x", domain="other.test")),
            ("other path", self._cookie("sid", "x", path="/other")),
            ("expired", self._cookie("sid", "x", expires=50)),
        )
        for label, cookie in cases:
            with self.subTest(case=label):
                chain = self.chain()
                self.assert_kind(
                    ErrorKind.REDIRECT_LOOP,
                    lambda ch=chain, c=cookie: ch.advance(
                        307, "/first", cookies=[c], now=100.0
                    ),
                )
        http_chain = RedirectChain(
            "http://example.test/first", "GET", {}, None, Deadline(30)
        )
        secure_cookie = self._cookie("sid", "x", secure=True)
        self.assert_kind(
            ErrorKind.REDIRECT_LOOP,
            lambda: http_chain.advance(
                307, "/first", cookies=[secure_cookie], now=100.0
            ),
        )


class ResponseTests(IsolatedAsyncioTestCase):
    async def test_response_limit_checks_declared_and_actual_bytes(self):
        async def chunks():
            yield b"abcd"
            yield b"ef"

        self.assertEqual(await read_bounded(chunks(), Deadline(1), limit=6), b"abcdef")
        for length in ("", "000007", "9" * 5000):
            with (
                self.subTest(length=length[:12]),
                self.assertRaises(HTTPPolicyError) as error,
            ):
                await read_bounded(
                    chunks(), Deadline(1), limit=5, content_length=length
                )
            self.assertEqual(error.exception.kind, ErrorKind.BODY_LIMIT)

    async def test_deadline_covers_a_stalled_stream(self):
        async def chunks():
            yield b"a"
            await asyncio.Event().wait()

        with self.assertRaises(HTTPPolicyError) as error:
            await read_bounded(chunks(), Deadline(0.02), limit=1024)
        self.assertEqual(error.exception.kind, ErrorKind.DEADLINE)

    async def test_early_network_timeout_does_not_claim_budget_expired(self):
        async def chunks():
            yield b"a"
            raise TimeoutError("sensitive delivery URL")

        with self.assertRaises(HTTPPolicyError) as error:
            await read_bounded(chunks(), Deadline(30))
        self.assertEqual(error.exception.kind, ErrorKind.NETWORK)
        self.assertNotIn("sensitive", str(error.exception))

    async def test_cancellation_is_not_translated_to_a_retry(self):
        entered = asyncio.Event()

        async def chunks():
            yield b"a"
            entered.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(read_bounded(chunks(), Deadline(30)))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    def test_content_preserves_json_text_charset_and_bounded_pdf(self):
        json_type = {"Content-Type": "application/problem+json; charset=utf-8"}
        self.assertEqual(
            format_response(b'{"status":403}', json_type),
            (json_type["Content-Type"], '{"status":403}'),
        )
        self.assertEqual(
            format_response(
                b"caf\xe9", {"content-type": "text/plain; charset=iso-8859-1"}
            )[1],
            "café",
        )
        self.assertEqual(
            format_response(
                b"x", {"content-type": "text/html; charset=unknown-fixture"}
            )[1],
            "x",
        )
        self.assertEqual(
            format_response(b"%PDF-", {"content-type": "Application/PDF"}),
            ("Application/PDF", "JVBERi0="),
        )
        with self.assertRaises(HTTPPolicyError):
            format_response(b"<p>Denied</p>", {"content-type": "application/pdf"})
        self.assertEqual(
            format_response(b"raw", {}, cookies_only=True), ("text/html", "")
        )
        with self.assertRaises(HTTPPolicyError) as error:
            format_response(b"raw", {"content-type": "application/octet-stream"})
        self.assertEqual(error.exception.kind, ErrorKind.UNSUPPORTED_CONTENT)

    def test_disposition_distinguishes_denial_and_positive_interstitial_evidence(self):
        html = {"Content-Type": "text/html"}
        challenge = {**html, "CF-Mitigated": "challenge"}
        self.assertEqual(
            response_disposition(403, challenge), Disposition.BROWSER_REQUIRED
        )
        self.assertEqual(response_disposition(403, html), Disposition.DENIED)
        self.assertEqual(response_disposition(429, challenge), Disposition.RATE_LIMITED)
        self.assertEqual(response_disposition(401, challenge), Disposition.DENIED)
        self.assertEqual(response_disposition(503, html), Disposition.RESPONSE)
        self.assertEqual(
            response_disposition(
                200,
                html,
                body=b"<body>Wait a moment, <strong>checking your browser</strong>...</body>",
            ),
            Disposition.BROWSER_REQUIRED,
        )
        self.assertEqual(
            response_disposition(
                200,
                html,
                body=b"<article>Help: wait a moment, checking your browser...</article>",
            ),
            Disposition.RESPONSE,
        )
        self.assertEqual(
            response_disposition(
                403,
                html,
                body=b"<script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'></script>Access denied",
            ),
            Disposition.DENIED,
        )

    def test_cookie_output_keeps_only_initial_or_final_url_scope(self):
        def cookie(
            name,
            domain,
            *,
            domain_specified=False,
            path="/",
            secure=False,
            expires=None,
            rest=None,
        ):
            return Cookie(
                0,
                name,
                "fixture",
                None,
                False,
                domain,
                domain_specified,
                domain.startswith("."),
                path,
                True,
                secure,
                expires,
                expires is None,
                None,
                None,
                rest or {},
                False,
            )

        jar = [
            cookie(
                "host", "example.test", rest={"HttpOnly": None, "SameSite": "Strict"}
            ),
            cookie("domain", ".example.test", domain_specified=True),
            cookie("other", "other.test"),
            cookie("secure", "example.test", secure=True),
            cookie("wrongpath", "example.test", path="/accounts"),
            cookie("path", "example.test", path="/account"),
            cookie("expired", "example.test", expires=100),
            cookie("subdomain", "sub.example.test"),
        ]
        records = scoped_cookies(
            jar,
            ["https://example.test/account/profile", "http://sub.example.test/"],
            now=200,
        )
        values = {row["name"]: row for row in records}
        self.assertEqual(set(values), {"host", "domain", "secure", "path", "subdomain"})
        self.assertEqual(values["host"]["sameSite"], "Strict")
        self.assertTrue(values["host"]["httpOnly"])
        self.assertNotIn("sameSite", values["domain"])
        self.assertEqual(
            {
                row["name"]
                for row in scoped_cookies(jar, ["http://sub.example.test/"], now=200)
            },
            {"domain", "subdomain"},
        )
