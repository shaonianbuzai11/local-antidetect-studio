"""Automated unit and integration tests for LocalAntiDetect Studio."""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import StudioApp, make_handler
from browser_launcher import write_fingerprint_extension
from db import Database
from proxy_engine import LocalProxyBridge, parse_proxy_batch, parse_proxy_line
from platform_adapters import get_adapter
from ai_rewriter import build_platform_prompt, scan_content_folder
from publisher_engine import PublishTaskManager


class TestStudioCore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.profiles_dir = self.base / "profiles"
        self.db = Database(self.base / "test.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_proxy_parser(self) -> None:
        p1 = parse_proxy_line("socks5://alice:s3cr3t@10.0.0.1:1080 #US Node")
        self.assertEqual(p1["protocol"], "socks5")
        self.assertEqual(p1["username"], "alice")
        self.assertEqual(p1["password"], "s3cr3t")
        self.assertEqual(p1["host"], "10.0.0.1")
        self.assertEqual(p1["port"], 1080)
        self.assertEqual(p1["name"], "US Node")

        items, errs = parse_proxy_batch(
            "http://127.0.0.1:7890 #Clash\n"
            "192.168.1.5:8080:bob:pwd\n"
            "# comment\n"
        )
        self.assertEqual(len(errs), 0)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[1]["username"], "bob")

    def test_db_crud_and_auto_match(self) -> None:
        p_us = self.db.create_proxy({"name": "US-1", "protocol": "socks5", "host": "1.1.1.1", "port": 1080, "region": "US", "status": "active"})
        p_cn = self.db.create_proxy({"name": "CN-1", "protocol": "http", "host": "2.2.2.2", "port": 8080, "region": "CN", "status": "active"})

        a1 = self.db.create_account({"name": "TT-US", "platform": "TikTok", "region": "US"}, self.profiles_dir)
        a2 = self.db.create_account({"name": "DY-CN", "platform": "抖音", "region": "CN"}, self.profiles_dir)

        res = self.db.auto_match_proxies()
        self.assertEqual(res["matched"], 2)
        self.assertEqual(res["unmatched"], 0)

        acc1 = self.db.get_account(a1)
        acc2 = self.db.get_account(a2)
        self.assertEqual(acc1["proxy_id"], p_us)
        self.assertEqual(acc2["proxy_id"], p_cn)

    def test_conflict_detection(self) -> None:
        pid = self.db.create_proxy({"name": "Shared-US", "protocol": "http", "host": "3.3.3.3", "port": 8080, "region": "US"})
        self.db.create_account({"name": "TT-1", "platform": "TikTok", "region": "US", "proxy_id": pid}, self.profiles_dir)
        self.db.create_account({"name": "TT-2", "platform": "TikTok", "region": "US", "proxy_id": pid}, self.profiles_dir)
        accounts = self.db.list_accounts()
        self.assertTrue(all(a["ip_conflict"] for a in accounts))

    def test_fingerprint_extension_and_command(self) -> None:
        aid = self.db.create_account({"name": "UK-1", "platform": "YouTube", "region": "UK"}, self.profiles_dir)
        acc = self.db.get_account(aid)
        ext_dir = write_fingerprint_extension(acc)
        self.assertTrue((ext_dir / "manifest.json").is_file())
        self.assertTrue((ext_dir / "guard.js").is_file())
        guard_text = (ext_dir / "guard.js").read_text(encoding="utf-8")
        self.assertIn("Europe/London", guard_text)

    def test_local_http_auth_bridge(self) -> None:
        # Spin up a mock authenticated HTTP CONNECT upstream proxy
        received_auth: list[str] = []
        stop_flag = threading.Event()

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        srv_port = srv.getsockname()[1]

        # Echo target server
        echo_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        echo_srv.bind(("127.0.0.1", 0))
        echo_srv.listen(4)
        echo_port = echo_srv.getsockname()[1]

        def run_echo() -> None:
            while not stop_flag.is_set():
                echo_srv.settimeout(0.2)
                try:
                    c, _ = echo_srv.accept()
                except TimeoutError:
                    continue
                data = c.recv(1024)
                c.sendall(b"ECHO:" + data)
                c.close()

        def run_mock_proxy() -> None:
            while not stop_flag.is_set():
                srv.settimeout(0.2)
                try:
                    c, _ = srv.accept()
                except TimeoutError:
                    continue
                req = c.recv(4096).decode("latin1")
                for line in req.split("\r\n"):
                    if line.lower().startswith("proxy-authorization:"):
                        received_auth.append(line)
                target = socket.create_connection(("127.0.0.1", echo_port))
                c.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                t1 = threading.Thread(target=lambda: _relay(c, target), daemon=True)
                t2 = threading.Thread(target=lambda: _relay(target, c), daemon=True)
                t1.start()
                t2.start()

        def _relay(src: socket.socket, dst: socket.socket) -> None:
            try:
                while True:
                    d = src.recv(4096)
                    if not d:
                        break
                    dst.sendall(d)
            except Exception:
                pass

        threading.Thread(target=run_echo, daemon=True).start()
        threading.Thread(target=run_mock_proxy, daemon=True).start()

        bridge = LocalProxyBridge({
            "protocol": "http",
            "host": "127.0.0.1",
            "port": srv_port,
            "username": "u1",
            "password": "p1",
        })
        local_port = bridge.start()
        try:
            with socket.create_connection(("127.0.0.1", local_port), timeout=5) as client:
                client.sendall(f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n".encode("ascii"))
                resp = client.recv(1024)
                self.assertIn(b"200", resp)
                client.sendall(b"hello-ip")
                out = client.recv(1024)
                self.assertEqual(out, b"ECHO:hello-ip")
                self.assertTrue(len(received_auth) >= 1)
        finally:
            stop_flag.set()
            bridge.stop()
            srv.close()
            echo_srv.close()

    def test_rest_api_end_to_end(self) -> None:
        app = StudioApp(base_dir=self.base)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            # Batch import proxies
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/proxies/batch",
                data=json.dumps({"text": "socks5://u:p@9.9.9.9:1080 #US9", "default_region": "US"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as r:
                res = json.loads(r.read().decode())
                self.assertEqual(res["created"], 1)

            # Create account
            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/accounts",
                data=json.dumps({"name": "IG-US-01", "platform": "Instagram", "region": "US"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req2) as r:
                res2 = json.loads(r.read().decode())
                self.assertTrue(res2["ok"])

            # Check state
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state") as r:
                state = json.loads(r.read().decode())
                self.assertEqual(len(state["accounts"]), 1)
                self.assertEqual(len(state["proxies"]), 1)
        finally:
            server.shutdown()
            server.server_close()


    def test_platform_adapters(self) -> None:
        for name in ("TikTok", "YouTube", "抖音", "小红书", "视频号", "公众号", "小宇宙", "喜马拉雅", "知识星球", "微博", "知乎"):
            ad = get_adapter(name)
            self.assertTrue(ad.publish_url.startswith("https://"))

    def test_ai_folder_scan_and_prompt(self) -> None:
        (self.base / "demo.mp4").write_bytes(b"fakevideo")
        (self.base / "script.txt").write_text("测试脚本内容", encoding="utf-8")
        res = scan_content_folder(str(self.base))
        self.assertEqual(len(res["media_files"]), 1)
        self.assertEqual(len(res["text_files"]), 1)
        p = build_platform_prompt({"platform": "小红书", "region": "CN"}, "测试标题", "测试脚本内容")
        self.assertIn("小红书", p)

    def test_publisher_debug_log(self) -> None:
        mgr = PublishTaskManager(self.db)
        mgr._log_debug("self-check probe")
        self.assertTrue(mgr.debug_log_path.is_file())
        self.assertIn("self-check probe", mgr.debug_log_path.read_text(encoding="utf-8"))

if __name__ == "__main__":
    unittest.main(verbosity=2)
