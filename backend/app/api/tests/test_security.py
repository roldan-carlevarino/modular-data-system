import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import safe_http
from demo_guard import DemoRestrictionMiddleware, demo_path_allowed
from routers.auth import DEMO_USERNAME, create_access_token


def _app():
    app = FastAPI()
    app.add_middleware(DemoRestrictionMiddleware)

    @app.get("/rss/top")
    def rss():
        return {"ok": True}

    @app.get("/knowledge/concepts")
    def intel():
        return {"ok": True}

    @app.post("/rss/refresh")
    def rss_write():
        return {"ok": True}

    return app


class DemoGuardTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(_app())
        self.demo = {"Authorization": f"Bearer {create_access_token(DEMO_USERNAME)}"}
        self.admin = {"Authorization": f"Bearer {create_access_token('admin')}"}

    def test_demo_can_read_allowed_module(self):
        self.assertEqual(self.client.get("/rss/top", headers=self.demo).status_code, 200)

    def test_demo_blocked_from_sensitive_module(self):
        res = self.client.get("/knowledge/concepts", headers=self.demo)
        self.assertEqual(res.status_code, 403)
        self.assertIn("demo", res.json()["detail"].lower())

    def test_demo_cannot_write_even_in_allowed_module(self):
        self.assertEqual(self.client.post("/rss/refresh", headers=self.demo).status_code, 403)

    def test_regular_user_unaffected(self):
        self.assertEqual(self.client.get("/knowledge/concepts", headers=self.admin).status_code, 200)

    def test_prefix_match_is_per_segment(self):
        self.assertTrue(demo_path_allowed("/math", ("/math",)))
        self.assertTrue(demo_path_allowed("/math/stats", ("/math",)))
        self.assertFalse(demo_path_allowed("/mathematics-private", ("/math",)))


def _addrinfo(ip):
    return lambda *a, **k: [(None, None, None, "", (ip, 0))]


class SafeHttpTests(unittest.TestCase):
    def test_rejects_non_http_schemes(self):
        for url in ("file:///etc/passwd", "ftp://example.com/x", "gopher://x", ""):
            with self.assertRaises(ValueError):
                safe_http.require_public_http_url(url)

    def test_rejects_private_and_metadata_addresses(self):
        for ip in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1",
                   "::ffff:127.0.0.1", "0.0.0.0"):
            with patch("safe_http.socket.getaddrinfo", _addrinfo(ip)):
                with self.assertRaises(ValueError, msg=ip):
                    safe_http.require_public_http_url("http://internal.example/")

    def test_accepts_public_address(self):
        with patch("safe_http.socket.getaddrinfo", _addrinfo("93.184.216.34")):
            safe_http.require_public_http_url("https://example.com/jobs")

    def test_redirect_to_private_address_is_rejected(self):
        handler = safe_http._SafeRedirectHandler()
        with patch("safe_http.socket.getaddrinfo", _addrinfo("127.0.0.1")):
            with self.assertRaises(ValueError):
                handler.redirect_request(None, None, 302, "Found", {}, "http://localhost/admin")


if __name__ == "__main__":
    unittest.main()
