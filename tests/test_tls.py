"""HTTPS / TLS 支持测试：证书生成、解析、HTTPS 监听、HTTP 跳转与证书下载。"""

import http.client
import json
import os
import shutil
import socket
import ssl
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim import tls
from loadsim.daemon import Daemon

OPENSSL = bool(tls._openssl())


def _free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def _base(tmp, tls_port=None, plain_port=None, tls_on=True):
    api = {"host": "127.0.0.1", "port": plain_port or 0, "token": "test-token-123456"}
    if tls_port is not None:
        api["tls_port"] = tls_port
    if tls_on is not None:
        api["tls"] = bool(tls_on)
    return {
        "data_dir": tmp,
        "log_dir": os.path.join(tmp, "logs"),
        "export_dir": os.path.join(tmp, "exports"),
        "log_level": "WARNING",
        "retention_days": 0,
        "db_path": os.path.join(tmp, "db.sqlite"),
        "pid_file": os.path.join(tmp, "pid"),
        "api": api,
    }


@unittest.skipUnless(OPENSSL, "需要 openssl 命令生成自签名证书")
class CertTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_tls_")
        self.base = _base(self.tmp, tls_port=18443)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_generate_creates_cert_with_san(self):
        info = tls.generate(self.base, hosts=["localhost", "127.0.0.1", "10.0.0.10",
                                             "loadsim-test"])
        cert, key = tls.paths(self.base)
        self.assertTrue(os.path.isfile(cert))
        self.assertTrue(os.path.isfile(key))
        self.assertIn("10.0.0.10", info["alt_names"])
        self.assertIn("loadsim-test", info["alt_names"])
        self.assertTrue(info["self_signed"])
        self.assertGreater(info["not_after"], info["not_before"])
        self.assertIn(":", info["fingerprint"])

    def test_generate_reuses_valid_cert_unless_forced(self):
        first = tls.generate(self.base, hosts=["localhost", "127.0.0.1"])
        again = tls.generate(self.base, hosts=["localhost", "127.0.0.1"])
        self.assertEqual(first["fingerprint"], again["fingerprint"])
        forced = tls.generate(self.base, hosts=["localhost", "127.0.0.1"], force=True)
        self.assertNotEqual(first["fingerprint"], forced["fingerprint"])

    def test_regenerates_when_san_misses_host(self):
        first = tls.generate(self.base, hosts=["localhost", "127.0.0.1"])
        second = tls.generate(self.base, hosts=["localhost", "127.0.0.1", "10.10.10.10"])
        self.assertNotEqual(first["fingerprint"], second["fingerprint"])
        self.assertIn("10.10.10.10", second["alt_names"])

    def test_ipv6_notation_does_not_force_regeneration(self):
        """openssl 把 ::1 写成 0:0:0:0:0:0:0:1，复用判断不能因此每次重建证书。"""
        first = tls.generate(self.base, hosts=["localhost", "127.0.0.1", "::1"])
        self.assertIn("0:0:0:0:0:0:0:1", first["alt_names"])
        second = tls.generate(self.base, hosts=["localhost", "127.0.0.1", "::1"])
        self.assertEqual(first["fingerprint"], second["fingerprint"])

    def test_settings_require_certificate(self):
        self.assertFalse(tls.enabled(self.base))
        self.assertIsNone(tls.settings(self.base))
        tls.generate(self.base, hosts=["localhost", "127.0.0.1"])
        settings = tls.settings(self.base)
        self.assertIsNotNone(settings)
        self.assertEqual(settings["port"], 18443)
        self.assertEqual(settings["redirect"], "off")

    def test_settings_can_be_disabled(self):
        tls.generate(self.base, hosts=["localhost", "127.0.0.1"])
        self.base["api"]["tls"] = False
        self.assertIsNone(tls.settings(self.base))

    def test_describe_missing_cert_returns_none(self):
        self.assertIsNone(tls.describe(os.path.join(self.tmp, "none.crt")))

    def test_trust_steps_mention_trusted_root(self):
        text = "\n".join(tls.trust_steps("/var/lib/loadsim/tls/server.crt", 8088))
        self.assertIn("受信任的根证书颁发机构", text)
        self.assertIn("loadsim.crt", text)
        self.assertIn("https://", text)


@unittest.skipUnless(OPENSSL, "需要 openssl 命令生成自签名证书")
class TlsServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_tls_srv_")
        self.tls_port = _free_port()
        self.plain_port = _free_port()
        self.base = _base(self.tmp, tls_port=self.tls_port, plain_port=self.plain_port)
        self.base["api"]["tls_redirect"] = "browser"   # 本组用例验证跳转行为
        tls.generate(self.base, hosts=["localhost", "127.0.0.1"])
        self.cert, _key = tls.paths(self.base)
        self.daemon = Daemon(self.base, httpd_port=self.plain_port)
        self.daemon.start()

    def tearDown(self):
        try:
            self.daemon.shutdown()
        except Exception:                                     # noqa: BLE001
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _https(self, path, method="GET"):
        context = ssl.create_default_context(cafile=self.cert)
        conn = http.client.HTTPSConnection("127.0.0.1", self.tls_port, timeout=20, context=context)
        try:
            conn.request(method, path)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def _plain(self, path, accept=None, method="GET"):
        conn = http.client.HTTPConnection("127.0.0.1", self.plain_port, timeout=20)
        headers = {}
        if accept:
            headers["Accept"] = accept
        try:
            conn.request(method, path, headers=headers)
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def test_https_health_uses_verified_certificate(self):
        status, body = self._https("/api/v1/health")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["tls"]["enabled"])
        self.assertIn("127.0.0.1", data["tls"]["alt_names"])

    def test_https_serves_webui(self):
        status, body = self._https("/")
        self.assertEqual(status, 200)
        self.assertIn("loadsim", body.decode("utf-8"))

    def test_plain_api_still_available(self):
        status, _headers, body = self._plain("/api/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["status"], "ok")

    def test_browser_request_redirects_to_https(self):
        status, headers, _body = self._plain("/", accept="text/html,application/xhtml+xml")
        self.assertEqual(status, 301)
        self.assertTrue(headers.get("Location", "").startswith("https://127.0.0.1:%d/" % self.tls_port))

    def test_api_request_is_not_redirected(self):
        status, _headers, body = self._plain("/api/v1/health", accept="text/html")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["status"], "ok")

    def test_certificate_download_over_http(self):
        status, headers, body = self._plain("/loadsim.crt")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/x-x509-ca-cert")
        self.assertTrue(body.decode("ascii").startswith("-----BEGIN CERTIFICATE-----"))

    def test_tls_info_endpoint(self):
        status, body = self._https("/api/v1/tls")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["enabled"])
        self.assertEqual(data["port"], self.tls_port)
        self.assertTrue(data["steps"])


class TlsDisabledTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_tls_off_")
        self.base = _base(self.tmp, tls_port=None, plain_port=0, tls_on=False)
        self.daemon = Daemon(self.base, httpd_port=0)
        self.daemon.start()
        self.port = self.daemon.httpd.server_address[1]

    def tearDown(self):
        try:
            self.daemon.shutdown()
        except Exception:                                     # noqa: BLE001
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_http_only_when_tls_disabled(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            conn.request("GET", "/api/v1/health")
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()
        self.assertEqual(data["status"], "ok")
        self.assertFalse(data["tls"]["enabled"])

    def test_no_redirect_without_tls(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            conn.request("GET", "/", headers={"Accept": "text/html"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
        finally:
            conn.close()

    def test_cert_download_returns_404(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            conn.request("GET", "/loadsim.crt")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 404)
        finally:
            conn.close()


@unittest.skipUnless(OPENSSL, "需要 openssl 命令生成自签名证书")
class TlsNoRedirectTest(unittest.TestCase):
    """api.tls_redirect=off（默认）时：HTTP 端口仍保留，接口与证书下载可用且不跳转。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_tls_noredirect_")
        self.tls_port = _free_port()
        self.plain_port = _free_port()
        self.base = _base(self.tmp, tls_port=self.tls_port, plain_port=self.plain_port)
        tls.generate(self.base, hosts=["localhost", "127.0.0.1"])
        self.daemon = Daemon(self.base, httpd_port=self.plain_port)
        self.daemon.start()

    def tearDown(self):
        try:
            self.daemon.shutdown()
        except Exception:                                     # noqa: BLE001
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _plain(self, path, accept="text/html"):
        conn = http.client.HTTPConnection("127.0.0.1", self.plain_port, timeout=20)
        try:
            conn.request("GET", path, headers={"Accept": accept})
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_http_port_serves_api_without_redirect(self):
        status, body = self._plain("/api/v1/health", accept="application/json")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["status"], "ok")

    def test_http_page_is_not_redirected(self):
        status, _body = self._plain("/")
        self.assertEqual(status, 200)

    def test_cert_download_available(self):
        status, body = self._plain("/loadsim.crt")
        self.assertEqual(status, 200)
        self.assertIn(b"BEGIN CERTIFICATE", body)


if __name__ == "__main__":
    unittest.main()
