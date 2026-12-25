# -*- coding: utf-8 -*-
"""代理池核心不变量回归测试（仅临时目录 + 127.0.0.1 假代理，不访问真实业务/配置文件）。

运行：python tools/test_proxy_pool.py
覆盖：租约续期/失效、绑定与启停/改密撤销、健康检查代际与计数竞态、
      请求强制走代理、302 拒绝、单请求预算、流式慢响应看门狗、凭据脱敏。
"""
import base64
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from cryptography.fernet import Fernet

os.environ["FERNET_KEY"] = Fernet.generate_key().decode()
_BOOT_TMP = tempfile.TemporaryDirectory(prefix="hyrz-proxy-test-boot-")
os.environ["HYRZ_DB"] = os.path.join(_BOOT_TMP.name, "boot.db")

import db  # noqa: E402
import proxy_pool  # noqa: E402
import checkin  # noqa: E402


class _FakeProxy:
    """极简 HTTP 代理：只认本机测试路径，响应完全由测试控制。"""

    def __init__(self):
        self.requests = []
        self.lock = threading.Lock()
        self.delay = 0.0
        self.redirect_url = ""
        self.stop_event = threading.Event()
        self.expected_proxy_auth = ""
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                parent._handle(self, "GET")

            def do_POST(self):
                parent._handle(self, "POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def _json(self, handler, payload):
        body = json.dumps(payload).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        try:
            handler.wfile.write(body)
            handler.wfile.flush()
        except Exception:
            pass
        handler.close_connection = True

    def _handle(self, handler, method):
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        parts = urlsplit(handler.path)
        path = parts.path or "/"
        rec = {"method": method, "path": path, "proxy_auth": handler.headers.get("Proxy-Authorization", ""),
               "host": handler.headers.get("Host", ""), "body": body}
        with self.lock:
            self.requests.append(rec)
        if path == "/close":
            handler.close_connection = True
            try:
                handler.connection.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            return
        if path == "/redirect":
            handler.send_response(302)
            handler.send_header("Location", self.redirect_url)
            handler.send_header("Content-Length", "0")
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.close_connection = True
            return
        if path in ("/sleep", "/health"):
            time.sleep(self.delay)
            self._json(handler, {"ok": True})
            return
        if path == "/trickle":
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", "500")
            handler.send_header("Connection", "close")
            handler.end_headers()
            for _ in range(500):
                if self.stop_event.is_set():
                    break
                try:
                    handler.wfile.write(b" ")
                    handler.wfile.flush()
                except Exception:
                    break
                self.stop_event.wait(0.05)
            handler.close_connection = True
            return
        self._json(handler, {"ok": True})

    def stop(self):
        self.stop_event.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


class _DirectTarget:
    """不应被访问的直接目标服务器；用于验证重定向/绕过没有打到直连目标。"""

    def __init__(self):
        self.hits = 0
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                parent.hits += 1
                body = b'{"leaked":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                self.close_connection = True

            do_POST = do_GET

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.url = "http://127.0.0.1:%s/leak" % self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


class ProxyPoolCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hyrz-proxy-test-")
        self._old_db = db.DB_PATH
        self._old_key = db.KEY_PATH
        self._old_cfg = proxy_pool._cfg
        self._old_timeout = checkin.HTTP_TIMEOUT
        self._old_retries = checkin.HTTP_RETRIES
        db.DB_PATH = os.path.join(self.tmp.name, "test.db")
        db.KEY_PATH = os.path.join(self.tmp.name, "unused-fernet-key")
        db.init_db()
        self.cfg = {"ttl": 30, "wait": 0, "health_timeout": 1, "health_url": "http://127.0.0.1:9/",
                    "failure_threshold": 3, "health_interval_minutes": 15}
        proxy_pool._cfg = lambda: dict(self.cfg)
        self.proxies = []
        self.targets = []

    def tearDown(self):
        for p in self.proxies:
            try:
                p.stop()
            except Exception:
                pass
        for t in self.targets:
            try:
                t.stop()
            except Exception:
                pass
        proxy_pool._cfg = self._old_cfg
        checkin.HTTP_TIMEOUT = self._old_timeout
        checkin.HTTP_RETRIES = self._old_retries
        db.DB_PATH = self._old_db
        db.KEY_PATH = self._old_key
        self.tmp.cleanup()

    def _fake_proxy(self):
        p = _FakeProxy()
        self.proxies.append(p)
        return p

    def _direct_target(self):
        t = _DirectTarget()
        self.targets.append(t)
        return t

    def _proxy_row(self, port, username="puser", password="proxysecretA", **over):
        data = {"name": "p-%s" % port, "scheme": "http", "host": "127.0.0.1", "port": port,
                "username": username, "password": password, "enabled": 1, "max_concurrency": 1}
        data.update(over)
        return proxy_pool.create_proxy(data)

    def _account(self, remark, proxy_id):
        return db.create_account({"remark": remark, "credential": {"openid": "test-openid"},
                                  "proxy_id": proxy_id, "enabled": 1})

    def _client(self, account_id):
        return checkin.HyrzClient({"openid": "ou-test", "acctype": "qc", "appid": "app-test",
                                   "access_token": "test-access-token"}, account_id=account_id)

    def _lease_count(self, account_id=None):
        conn = db.get_conn()
        try:
            if account_id is None:
                return conn.execute("SELECT COUNT(*) FROM proxy_leases").fetchone()[0]
            return conn.execute("SELECT COUNT(*) FROM proxy_leases WHERE account_id=?", (account_id,)).fetchone()[0]
        finally:
            conn.close()

    # ---------- 强制代理 + 脱敏 ----------
    def test_request_forced_via_bound_proxy_and_mapping_redacted(self):
        fake = self._fake_proxy()
        fake.expected_proxy_auth = "Basic " + base64.b64encode(b"puser:proxysecretA").decode()
        row = self._proxy_row(fake.port)
        aid = self._account("a", row["id"])
        client = self._client(aid)
        self.assertFalse(client.s.trust_env)
        with proxy_pool.lease(aid, wait=0) as held:
            self.assertNotIn("password", held.proxy)
            self.assertEqual(held.proxy.get("proxy_url", ""), "")
            mapping = proxy_pool.proxies_for_request(aid)
            self.assertEqual(mapping.proxy_id, row["id"])
            self.assertTrue(time.monotonic() <= mapping.deadline_monotonic <= time.monotonic() + 30.1)
            self.assertNotIn("puser", repr(mapping))
            self.assertNotIn("proxysecretA", repr(mapping))
            self.assertNotIn("@", repr(mapping))
            self.assertNotIn("puser", str(mapping))
            status, data = client._post("http://127.0.0.1:9/ok?x=1", "a=1")
            self.assertEqual(status, 200)
            self.assertEqual(data, {"ok": True})
        self.assertEqual(len(fake.requests), 1)
        self.assertEqual(fake.requests[0]["path"], "/ok")
        self.assertEqual(fake.requests[0]["method"], "POST")
        self.assertEqual(fake.requests[0]["proxy_auth"], fake.expected_proxy_auth)
        self.assertEqual(fake.requests[0]["body"], b"a=1")
        self.assertEqual(self._lease_count(aid), 0)
        public = proxy_pool.get_proxy(row["id"])
        self.assertEqual(public["proxy_url"], "")
        self.assertNotIn("password", public)
        self.assertNotIn("password_enc", public)
        self.assertNotIn("proxysecretA", json.dumps(public, ensure_ascii=False))

    def test_302_is_rejected_without_retry_or_direct_target(self):
        direct = self._direct_target()
        fake = self._fake_proxy()
        fake.redirect_url = direct.url
        row = self._proxy_row(fake.port)
        aid = self._account("a", row["id"])
        client = self._client(aid)
        checkin.HTTP_TIMEOUT = 2
        checkin.HTTP_RETRIES = 1
        with proxy_pool.lease(aid, wait=0):
            with self.assertRaises(proxy_pool.ProxyTransportError) as ctx:
                client._post("http://127.0.0.1:9/redirect", "a=1")
        self.assertEqual(str(ctx.exception), "RedirectRejected")
        self.assertEqual(direct.hits, 0)
        self.assertEqual([r["path"] for r in fake.requests], ["/redirect"])
        self.assertEqual(self._lease_count(aid), 0)

    # ---------- 预算 / 慢响应 / 重试 ----------
    def test_slow_headers_obey_request_budget(self):
        fake = self._fake_proxy()
        fake.delay = 2.0
        row = self._proxy_row(fake.port)
        aid = self._account("a", row["id"])
        client = self._client(aid)
        checkin.HTTP_TIMEOUT = 0.3
        checkin.HTTP_RETRIES = 0
        with proxy_pool.lease(aid, wait=0):
            t0 = time.monotonic()
            with self.assertRaises(proxy_pool.ProxyTransportError):
                client._post("http://127.0.0.1:9/sleep", "a=1")
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.9)

    def test_trickle_body_aborted_at_hard_deadline(self):
        fake = self._fake_proxy()
        row = self._proxy_row(fake.port)
        aid = self._account("a", row["id"])
        client = self._client(aid)
        checkin.HTTP_TIMEOUT = 0.35
        checkin.HTTP_RETRIES = 0
        with proxy_pool.lease(aid, wait=0):
            t0 = time.monotonic()
            with self.assertRaises(proxy_pool.ProxyTransportError):
                client._post("http://127.0.0.1:9/trickle", "a=1")
            elapsed = time.monotonic() - t0
        # 无看门狗时每 50ms 一字节/500 字节会远超预算；这里必须在预算附近中止。
        self.assertLess(elapsed, 1.0)
        self.assertGreaterEqual(elapsed, 0.25)

    def test_retry_sleep_never_exceeds_overall_budget(self):
        fake = self._fake_proxy()
        row = self._proxy_row(fake.port)
        aid = self._account("a", row["id"])
        client = self._client(aid)
        checkin.HTTP_TIMEOUT = 0.35
        checkin.HTTP_RETRIES = 3
        with proxy_pool.lease(aid, wait=0):
            t0 = time.monotonic()
            with self.assertRaises(proxy_pool.ProxyTransportError) as ctx:
                client._post("http://127.0.0.1:9/close", "a=1")
            elapsed = time.monotonic() - t0
        self.assertNotIn("puser", str(ctx.exception))
        self.assertNotIn("proxysecretA", str(ctx.exception))
        self.assertNotIn("127.0.0.1", str(ctx.exception))
        self.assertLess(elapsed, 0.9)
        self.assertEqual(len(fake.requests), 1)

    def test_lease_is_renewed_by_each_request_and_expires_when_idle(self):
        fake = self._fake_proxy()
        row = self._proxy_row(fake.port)
        aid = self._account("a", row["id"])
        with proxy_pool.lease(aid, ttl=1, wait=0):
            first = proxy_pool.proxies_for_request(aid)
            time.sleep(0.6)
            second = proxy_pool.proxies_for_request(aid)
            self.assertGreater(second.expires_at, first.expires_at + 0.4)
            self.assertEqual(first.proxy_id, second.proxy_id)
            # 已超过最初到期点，但在第二次续租后 1s 内，必须仍有效。
            time.sleep(0.6)
            third = proxy_pool.proxies_for_request(aid)
            self.assertGreater(third.expires_at, second.expires_at + 0.4)
        self.assertEqual(self._lease_count(aid), 0)

    def test_expired_or_released_lease_never_returns_proxy(self):
        fake = self._fake_proxy()
        row = self._proxy_row(fake.port)
        aid = self._account("a", row["id"])
        with proxy_pool.lease(aid, ttl=1, wait=0):
            time.sleep(1.15)
            with self.assertRaises(proxy_pool.ProxyLeaseError):
                proxy_pool.proxies_for_request(aid)
        with self.assertRaises(proxy_pool.ProxyRequiredError):
            proxy_pool.proxies_for_request(aid)

    # ---------- 绑定/停用/改密撤销 ----------
    def test_rebind_directly_in_db_invalidates_old_lease_context(self):
        a = self._fake_proxy()
        b = self._fake_proxy()
        pa = self._proxy_row(a.port, username="ua", password="secretA")
        pb = self._proxy_row(b.port, username="ub", password="secretB")
        aid = self._account("a", pa["id"])
        with proxy_pool.lease(aid, wait=0):
            # 模拟 db.update_account 只改 accounts.proxy_id、尚未清租约的竞态窗口。
            conn = db.get_conn()
            conn.execute("UPDATE accounts SET proxy_id=? WHERE id=?", (pb["id"], aid))
            conn.commit()
            conn.close()
            with self.assertRaises(proxy_pool.ProxyLeaseError):
                proxy_pool.proxies_for_request(aid)
        # 即使租约上下文仍在，重新绑定后的下一次调用也只能拿到新代理。
        with proxy_pool.lease(aid, wait=0):
            m = proxy_pool.proxies_for_request(aid)
            self.assertEqual(m.proxy_id, pb["id"])
            self.assertNotIn("secretA", str(m))

    def test_set_account_proxy_deletes_lease_and_blocks_disabled(self):
        a = self._fake_proxy()
        b = self._fake_proxy()
        pa = self._proxy_row(a.port)
        pb = self._proxy_row(b.port, username="u2", password="secretB")
        aid = self._account("a", pa["id"])
        with proxy_pool.lease(aid, wait=0):
            proxy_pool.set_account_proxy(aid, pb["id"])
            self.assertEqual(self._lease_count(aid), 0)
            with self.assertRaises(proxy_pool.ProxyLeaseError):
                proxy_pool.proxies_for_request(aid)
        proxy_pool.update_proxy(pb["id"], {"enabled": 0})
        with self.assertRaises(ValueError):
            proxy_pool.set_account_proxy(aid, pb["id"])
        with self.assertRaises(ValueError):
            proxy_pool.delete_proxy(pb["id"])

    def test_disable_or_password_change_revokes_active_lease_and_stale_health(self):
        fake = self._fake_proxy()
        row = self._proxy_row(fake.port, password="oldsecret")
        aid = self._account("a", row["id"])
        with proxy_pool.lease(aid, wait=0):
            old_version = int(row["config_version"])
            updated = proxy_pool.update_proxy(row["id"], {"password": "newsecret"})
            self.assertEqual(int(updated["config_version"]), old_version + 1)
            self.assertEqual(self._lease_count(aid), 0)
            with self.assertRaises(proxy_pool.ProxyLeaseError):
                proxy_pool.proxies_for_request(aid)
            # 旧版本探针（成功或失败）都不得覆盖改密后的状态/计数。
            stale = proxy_pool._record_health(row["id"], {"ok": False, "latency_ms": 1}, config_version=old_version)
            self.assertTrue(stale["stale"])
            after = proxy_pool.get_proxy(row["id"], with_secret=True)
            self.assertEqual(after["status"], "unknown")
            self.assertEqual(int(after["fail_count"] or 0), 0)
            self.assertEqual(after["password"], "newsecret")
        with proxy_pool.lease(aid, wait=0):
            proxy_pool.update_proxy(row["id"], {"enabled": 0})
            with self.assertRaises((proxy_pool.ProxyLeaseError, proxy_pool.ProxyUnavailableError)):
                proxy_pool.proxies_for_request(aid)

    def test_health_probe_inflight_cannot_mark_password_changed_proxy_healthy(self):
        fake = self._fake_proxy()
        fake.delay = 0.25
        row = self._proxy_row(fake.port, password="oldsecret")
        result = {}
        thread = threading.Thread(target=lambda: result.update(
            proxy_pool.health_check(row["id"], timeout=2, url="http://127.0.0.1:9/health")))
        thread.start()
        deadline = time.monotonic() + 2
        while not fake.requests and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(fake.requests)
        proxy_pool.update_proxy(row["id"], {"password": "newsecret"})
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertTrue(result.get("stale"))
        persisted = proxy_pool.get_proxy(row["id"], with_secret=True)
        self.assertEqual(persisted["status"], "unknown")
        self.assertEqual(int(persisted["fail_count"] or 0), 0)

    def test_concurrent_failures_are_counted_atomically(self):
        fake = self._fake_proxy()
        self.cfg["failure_threshold"] = 8
        row = self._proxy_row(fake.port)
        version = int(row["config_version"])
        barrier = threading.Barrier(8)
        errors = []

        def worker():
            try:
                barrier.wait(timeout=3)
                proxy_pool._record_health(row["id"], {"ok": False, "latency_ms": 5}, config_version=version)
            except Exception as e:  # pragma: no cover - 失败时让测试断言看到
                errors.append(repr(e))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=8)
        self.assertEqual(errors, [])
        after = proxy_pool.get_proxy(row["id"])
        self.assertEqual(int(after["fail_count"] or 0), 8)
        self.assertEqual(after["status"], "unhealthy")

    def test_capacity_is_enforced_per_proxy_across_accounts(self):
        fake = self._fake_proxy()
        row = self._proxy_row(fake.port, max_concurrency=1)
        a1 = self._account("a1", row["id"])
        a2 = self._account("a2", row["id"])
        with proxy_pool.lease(a1, wait=0):
            with self.assertRaises(proxy_pool.ProxyUnavailableError):
                with proxy_pool.lease(a2, wait=0):
                    pass
        with proxy_pool.lease(a2, wait=0):
            self.assertEqual(proxy_pool.proxies_for_request(a2).proxy_id, row["id"])

    def test_legacy_schema_migration_adds_config_version(self):
        fake = self._fake_proxy()
        # 新库由 db.init_db 直接建列；这里移除该列模拟升级前的旧库，验证懒迁移仍能补列且默认 1。
        conn = db.get_conn()
        try:
            conn.execute("DROP TABLE proxies")
            conn.execute("""CREATE TABLE proxies (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL DEFAULT '',
                scheme TEXT NOT NULL DEFAULT 'http', host TEXT NOT NULL, port INTEGER NOT NULL,
                username TEXT NOT NULL DEFAULT '', password_enc TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1, max_concurrency INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'unknown', latency_ms INTEGER,
                last_checked_at TEXT NOT NULL DEFAULT '', last_ok_at TEXT, fail_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            conn.commit()
            before = {r[1] for r in conn.execute("PRAGMA table_info(proxies)").fetchall()}
            self.assertNotIn("config_version", before)
        finally:
            conn.close()
        row = self._proxy_row(fake.port)
        self.assertEqual(int(row["config_version"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
