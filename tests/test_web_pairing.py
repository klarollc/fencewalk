"""F2 acceptance tests against an actual loopback listener."""

import http.client
import io
import os
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fencewalk import web
from test_web import GET_PATHS, Served, _request
from test_web_authority import MARKER, _label, _scratch_db

WRITE = "/entry/A2/label"
FORM = "application/x-www-form-urlencoded"


def request(s, method="GET", path="/", body="", headers=()):
    """Send the exact headers supplied, including duplicates."""
    conn = http.client.HTTPConnection("127.0.0.1", s.port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=True)
        for key, value in headers:
            conn.putheader(key, value)
        if not any(k.lower() == "content-length" for k, _ in headers):
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body.encode())
        with conn.getresponse() as resp:
            return resp.status, resp.headers, resp.read().decode()
    finally:
        conn.close()


def post(s, path, body, *, origins=None, cookies=None, hosts=None, types=(FORM,), extra=()):
    headers = []
    for key, values in (
        ("Host", [s.base[7:]] if hosts is None else hosts),
        ("Origin", [s.base] if origins is None else origins),
        ("Cookie", [s.cookie] if cookies is None else cookies),
        ("Content-Type", types),
    ):
        headers.extend((key, value) for value in values)
    return request(s, "POST", path, body, headers + list(extra))


class PairingTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = _scratch_db(tmp.name)

    def start(self, **kwargs):
        s = Served(self.db, **kwargs)
        self.enterContext(s)
        return s

    def refused(self, s, *, path=WRITE, body=None, status=403, **kwargs):
        before = self.db.read_bytes()
        if body is None:
            body = "label=UNKNOWN&csrf=" + s.csrf
        with patch.object(web, "_apply_post", wraps=web._apply_post) as apply:
            result, headers, text = post(s, path, body, **kwargs)
            apply.assert_not_called()
        self.assertEqual(before, self.db.read_bytes())
        self.assertEqual(result, status)
        self.assertNotIn("Set-Cookie", headers)
        self.assertNotIn(MARKER, text)
        if status == 403:
            self.assertEqual(text, "403 Forbidden\n")

    def test_anonymous_surface(self):
        s = self.start(paired=False)
        with patch.object(web, "Store") as store:
            for method in ("GET", "HEAD"):
                for path in (*GET_PATHS, "/missing?next=/inventory"):
                    status, headers, body = _request(s.base + path, method)
                    self.assertEqual((status, headers["Location"], body), (303, "/pair", ""))
                    self.assertNotIn("Set-Cookie", headers)
            status, headers, page = _request(s.base + "/pair")
            self.assertEqual(status, 200)
            self.assertNotIn("Set-Cookie", headers)
            self.assertEqual(page.count("<input"), 1)
            self.assertIn('type="password" name="code" autocomplete="off"', page)
            for secret in (MARKER, s.code, "csrf"):
                self.assertNotIn(secret, page)
            for path in (WRITE, "/model-pass/packet", "/logout"):
                self.refused(s, path=path, body="", extra=[("Content-Length", "1048577")])
            store.assert_not_called()

    def test_terminal_once(self):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            s = self.start()
            _request(s.base + "/inventory")
            self.assertEqual(post(s, "/pair", "code=" + s.code)[0], 403)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(s.terminal.output.splitlines(), [
            s.base + "/", s.code, "Pair within 5 minutes. If lost, restart Fencewalk.",
        ])
        self.assertTrue(s.terminal.closed)
        for secret in (s.code, s.csrf, s.cookie.split("=")[1]):
            self.assertNotIn(secret, repr(vars(s.server)))
            self.assertNotIn(secret, repr(s.server.session))

    def test_pair_atomic(self):
        s = self.start(paired=False)
        wrong = "code=" + "a" * 32
        failure = post(s, "/pair", wrong)
        self.assertEqual(failure[0], 403)
        barrier = threading.Barrier(2, timeout=5)

        def race(_):
            barrier.wait()
            return post(s, "/pair", "code=" + s.code)

        with ThreadPoolExecutor(2) as pool:
            win, lose = sorted(pool.map(race, range(2)), key=lambda r: r[0])
        self.assertEqual((win[0], lose[0]), (303, 403))
        replay = post(s, "/pair", "code=" + s.code)
        for result in (failure, lose, replay):
            self.assertEqual((result[0], result[2]), (403, "403 Forbidden\n"))
            self.assertNotIn("Set-Cookie", result[1])
        cookie = win[1]["Set-Cookie"].split(";")[0]
        self.assertEqual(request(s, headers=[("Host", s.base[7:]), ("Cookie", cookie)])[0], 200)

    def test_pair_input(self):
        s = self.start(paired=False)
        valid = "code=" + s.code
        for expected, body, options in (
            (400, "", {}), (400, "code=", {}), (400, "code=bad", {}),
            (400, valid + "&" + valid, {}), (400, valid + "&other=x", {}),
            (400, "other=" + s.code, {}), (400, valid, {"extra": [("Content-Length", "x")]}),
            (413, "x" * 1025, {}), (415, valid, {"types": ()}),
            (415, valid, {"types": ["text/plain"]}),
            (403, valid, {"origins": []}),
            (403, valid, {"origins": [], "extra": [("Referer", s.base + "/pair")]}),
            (403, valid, {"origins": [s.base, s.base]}),
            (403, valid, {"origins": [s.base + "/"]}),
            (403, valid, {"hosts": ["localhost:" + str(s.port)]}),
        ):
            self.refused(s, path="/pair", status=expected, body=body, **options)
        self.refused(s, path="/pair?x=y", status=400, body=valid)
        s.clock.advance(299)
        self.refused(s, path="/pair", body="code=" + "b" * 32)
        s.clock.advance(1)
        self.refused(s, path="/pair", body=valid)

    def test_host_first(self):
        s = self.start()
        host = s.base[7:]
        for hosts in ([], [host, host], ["user@" + host], [host + "/"], ["localhost"]):
            for method in ("GET", "HEAD", "PUT", "DELETE", "PATCH"):
                status, headers, _ = request(s, method, "/pair", headers=[("Host", h) for h in hosts])
                self.assertEqual(status, 403)
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(headers["Referrer-Policy"], "same-origin")
            self.refused(s, hosts=hosts, extra=[("Content-Length", "1048577"),
                                                ("X-Forwarded-Host", host)])
        for path, allow in (("/pair", "GET, HEAD, POST"), ("/logout", "POST")):
            status, headers, _ = _request(s.base + path, "PUT")
            self.assertEqual((status, headers["Allow"]), (405, allow))

    def test_origin_matrix(self):
        s = self.start()
        ref = ("Referer", s.base + "/inventory?label=UNKNOWN")
        self.refused(s, origins=[])
        for origins in (["null"], [""], ["http://["], ["https" + s.base[4:]],
                        [s.base + "/"], [s.base + "@example.org"], ["http://127.0.0.1"],
                        [s.base, s.base], [s.base + " " + s.base], ["http://evil.invalid"]):
            self.refused(s, origins=origins, extra=[ref])
        self.refused(s, origins=[], extra=[ref, ref])
        self.refused(s, origins=[], extra=[("Referer", s.base + "@evil.invalid/")])
        self.assertEqual(post(s, WRITE, "label=UNKNOWN&csrf=" + s.csrf,
                              origins=[], extra=[ref])[0], 303)
        self.assertEqual(_label(self.db, "A2"), "UNKNOWN")

    def test_cookie_contract(self):
        s = self.start(paired=False)
        forged = f"fw_session_{s.port}=" + "a" * 43
        status, headers, body = post(s, "/pair", "code=" + s.code, cookies=[forged])
        self.assertEqual((status, headers["Location"], body), (303, "/", ""))
        cookie, *attrs = headers["Set-Cookie"].split("; ")
        self.assertRegex(cookie, rf"^fw_session_{s.port}=[A-Za-z0-9_-]{{43}}$")
        self.assertNotEqual(cookie, forged)
        self.assertEqual(set(attrs), {"Path=/", "HttpOnly", "SameSite=Strict"})
        for value, want in ((forged, 303), (cookie + "; " + cookie, 303), (cookie, 200)):
            status, _, page = request(s, headers=[("Host", s.base[7:]), ("Cookie", value)])
            self.assertEqual(status, want)
            self.assertNotIn(cookie.split("=")[1], page)
            self.assertNotIn(s.code, page)

    def test_csrf_independence(self):
        a, b = self.start(), self.start()
        self.refused(a, cookies=[])
        self.refused(a, cookies=[b.cookie.replace(str(b.port), str(a.port), 1)])
        self.refused(a, cookies=[a.cookie, a.cookie])
        for path in (WRITE, "/model-pass/packet", "/logout"):
            for fields in ("", "token=" + a.csrf, "csrf=" + b.csrf,
                           "csrf=" + a.csrf + "&csrf=" + a.csrf):
                self.refused(a, path=path, body="label=UNKNOWN&" + fields)
        self.assertEqual(_request(a.base + "/")[0], 200)

    def test_business_regression(self):
        s = self.start()
        self.refused(s, status=413, extra=[("Content-Length", "1048577")])
        self.refused(s, path="/inventory", status=405)
        status, _, page = _request(s.base + WRITE, "POST", {"label": "invalid"})
        self.assertEqual(status, 400)
        self.assertIn('action="/logout"', page)
        self.assertIn(f'name="csrf" value="{s.csrf}"', page)
        self.assertEqual(_label(self.db, "A2"), "ON RECORD")
        status, headers, _ = _request(s.base + WRITE, "POST", {"label": "UNKNOWN"})
        self.assertEqual(status, 303)
        self.assertTrue(headers["Location"].startswith("/inventory"))
        self.assertEqual(_label(self.db, "A2"), "UNKNOWN")
        self.assertIn("attachment", _request(s.base + "/report.md")[1]["Content-Disposition"])

    def test_expiry_and_logout(self):
        s = self.start()
        s.clock.advance(1799)
        _request(s.base + "/", "HEAD")
        _request(s.base + "/missing")
        self.refused(s, body="csrf=no")
        s.clock.advance(1)
        self.refused(s)
        self.assertEqual(_request(s.base + "/")[0], 303)
        s = self.start()
        s.clock.wall += 1800
        self.refused(s)
        s = self.start()
        for _ in range(7):
            s.clock.advance(1000)
            self.assertEqual(_request(s.base + "/")[0], 200)
        s.clock.advance(200)
        self.refused(s)
        s = self.start()
        s.clock.advance(1799)
        self.assertEqual(_request(s.base + WRITE, "POST", {"label": "UNKNOWN"})[0], 303)
        s.clock.advance(1799)
        old = s.cookie
        status, headers, _ = _request(s.base + "/logout", "POST", {})
        self.assertEqual((status, headers["Location"]), (303, "/pair"))
        self.assertEqual(headers["Set-Cookie"],
                         f"fw_session_{s.port}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")
        self.assertFalse(s.cookie)
        self.refused(s, cookies=[old])
        self.refused(s, path="/pair", body="code=" + s.code)

    def test_logout_during_body_parsing(self):
        s = self.start()
        ready = threading.Event()
        release = threading.Event()
        original = web._Handler._write
        before = self.db.read_bytes()

        def observe(handler, *args):
            if handler.path == WRITE:
                self.assertTrue(handler.server.lock.locked())
            return original(handler, *args)

        parse = web.parse_qs

        def pause(raw, **kwargs):
            if raw.startswith("label="):
                ready.set()
                self.assertTrue(release.wait(5))
            return parse(raw, **kwargs)

        with (
            patch.object(web, "parse_qs", pause),
            patch.object(web._Handler, "_write", observe),
            patch.object(web, "_apply_post") as apply,
            ThreadPoolExecutor(1) as pool,
        ):
            pending = pool.submit(post, s, WRITE, "label=UNKNOWN&csrf=" + s.csrf)
            self.assertTrue(ready.wait(5))
            try:
                self.assertEqual(post(s, "/logout", "csrf=" + s.csrf)[0], 303)
            finally:
                release.set()
            self.assertEqual(pending.result()[0], 403)
            apply.assert_not_called()
        self.assertEqual(before, self.db.read_bytes())

    def test_exit_and_restart(self):
        old = Served(self.db)
        with old:
            cookie = old.cookie
        s = self.start(port=old.port, paired=False)
        self.refused(s, body="csrf=" + old.csrf, cookies=[cookie])
        self.refused(s, path="/pair", body="code=" + old.code)
        self.assertEqual(post(s, "/pair", "code=" + s.code)[0], 303)
        self.refused(s, body="csrf=" + old.csrf, cookies=[cookie])

    @unittest.skipUnless(os.name == "posix", "requires a POSIX controlling terminal")
    def test_redirected_terminal(self):
        # Start a new session and claim a pseudo-terminal independently of
        # stdin, stdout and stderr. No code is sent to a redirected stream.
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        result = subprocess.run(
            [sys.executable, "-c", """
import os, sys
from fencewalk.web import create_server
tty = os.open(sys.argv[1], os.O_RDWR)
with create_server("unused", "localhost", 0):
    pass
""", os.ttyname(slave)],
            start_new_session=True, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0)
        self.assertFalse(result.stdout or result.stderr)
        os.set_blocking(master, False)
        lines = os.read(master, 4096).decode().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertRegex(lines[0], r"^http://127[.]0[.]0[.]1:[1-9][0-9]*/$")
        self.assertTrue(len(lines[1]) == 32)
        self.assertEqual(lines[2], "Pair within 5 minutes. If lost, restart Fencewalk.")

    @unittest.skipUnless(os.name == "posix", "requires POSIX session detachment")
    def test_unattended_cli(self):
        result = subprocess.run(
            [sys.executable, "-m", "fencewalk", "serve", str(self.db), "--port", "0"],
            start_new_session=True, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 1)
        self.assertFalse(result.stdout)
        self.assertEqual(result.stderr,
                         b"error: Fencewalk pairing requires a writable controlling terminal.\n")

    def test_deployment_contract(self):
        with patch.object(web, "_Server") as server:
            for host in ("", "0.0.0.0", "::1", "127.0.0.2", "LOCALHOST", "192.0.2.1"):
                with self.assertRaises(ValueError):
                    web.create_server(self.db, host, 0)
            server.assert_not_called()
        for failure in (OSError(), io.StringIO()):
            with (
                patch.object(web, "_open_terminal", side_effect=[failure]),
                patch.object(web.secrets, "token_urlsafe") as generate
            ):
                with self.assertRaisesRegex(OSError, "controlling terminal"):
                    web.create_server(self.db, "localhost", 0)
                generate.assert_not_called()
        s = self.start(bind="localhost")
        self.assertEqual(s.server.server_address, ("127.0.0.1", s.port))
        with patch.object(web, "_open_terminal") as terminal:
            with self.assertRaises(OSError):
                web.create_server(self.db, "localhost", s.port)
            terminal.assert_not_called()
