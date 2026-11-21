"""Local HTTP Server & REST API for Local Anti-Detect IP & Account Studio."""

from __future__ import annotations

import json
import os
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from browser_launcher import BrowserManager, detect_browser_executable
from db import REGION_DEFAULTS, Database
from proxy_engine import check_proxy_connectivity, parse_proxy_batch
from ai_rewriter import generate_per_account_content, scan_content_folder
from publisher_engine import PublishTaskManager, is_playwright_available

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
PROFILES_DIR = DATA_DIR / "profiles"
STATIC_DIR = BASE_DIR / "static"


class StudioApp:
    """Container holding Database and BrowserManager instances."""

    def __init__(self, base_dir: Path | None = None) -> None:
        root = base_dir or BASE_DIR
        self.data_dir = root / "data"
        self.profiles_dir = self.data_dir / "profiles"
        self.profiles_dir.mkdir(parents=True, exist_ok=True)
        self.db = Database(self.data_dir / "studio.db")
        self.browser = BrowserManager(self.db)
        self.publisher = PublishTaskManager(self.db, self.browser)


def make_handler(app: StudioApp) -> type[BaseHTTPRequestHandler]:
    class RequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # Keep console clean

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/" or path == "/index.html":
                html_path = STATIC_DIR / "index.html"
                content = html_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

            if path == "/api/state":
                running_ids = set(app.browser.get_running_ids())
                accounts = app.db.list_accounts()
                for a in accounts:
                    a["running"] = a["id"] in running_ids
                proxies = app.db.list_proxies()
                custom_browser = app.db.get_setting("browser_executable", "")
                detected = detect_browser_executable(custom_browser)
                self._send_json(
                    {
                        "accounts": accounts,
                        "proxies": proxies,
                        "logs": app.db.list_launch_logs(80),
                        "publish_jobs": app.publisher.list_jobs(),
                        "publish_running": app.publisher.is_running(),
                        "regions": REGION_DEFAULTS,
                        "settings": {
                            "browser_executable": custom_browser,
                            "detected_browser": detected or "",
                            "profiles_dir": str(app.profiles_dir.resolve()),
                            "playwright_ready": is_playwright_available(),
                            "ai_base_url": app.db.get_setting("ai_base_url", "https://api.deepseek.com/v1"),
                            "ai_api_key": app.db.get_setting("ai_api_key", ""),
                            "ai_model": app.db.get_setting("ai_model", "deepseek-chat"),
                            "content_folder": app.db.get_setting("content_folder", ""),
                            "extra_extensions": app.db.get_setting("extra_extensions", ""),
                        },
                    }
                )
                return

            if path == "/api/export":
                self._send_json(app.db.export_all())
                return

            self._send_json({"error": "Not Found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json({"error": f"JSON 解析失败: {exc}"}, HTTPStatus.BAD_REQUEST)
                return

            try:
                if path == "/api/proxies":
                    pid = app.db.create_proxy(body)
                    self._send_json({"ok": True, "id": pid}, HTTPStatus.CREATED)
                    return

                if path == "/api/proxies/batch":
                    items, errors = parse_proxy_batch(
                        body.get("text", ""),
                        default_region=body.get("default_region", "OTHER"),
                    )
                    created_ids = [app.db.create_proxy(item) for item in items]
                    self._send_json({"ok": True, "created": len(created_ids), "errors": errors})
                    return

                if path.startswith("/api/proxies/") and path.endswith("/check"):
                    pid = int(path.split("/")[3])
                    proxy = app.db.get_proxy(pid)
                    if not proxy:
                        self._send_json({"error": "代理不存在"}, HTTPStatus.NOT_FOUND)
                        return
                    result = check_proxy_connectivity(proxy)
                    update_data = {k: v for k, v in result.items() if k != "error"}
                    app.db.update_proxy(pid, update_data)
                    self._send_json({"ok": result["status"] == "active", **result})
                    return

                if path == "/api/proxies/check-all":
                    proxies = app.db.list_proxies()
                    results = []
                    for p in proxies:
                        res = check_proxy_connectivity(p)
                        app.db.update_proxy(p["id"], {k: v for k, v in res.items() if k != "error"})
                        results.append({"id": p["id"], **res})
                    self._send_json({"ok": True, "checked": len(results), "results": results})
                    return

                if path == "/api/accounts":
                    aid = app.db.create_account(body, app.profiles_dir)
                    self._send_json({"ok": True, "id": aid}, HTTPStatus.CREATED)
                    return

                if path == "/api/accounts/auto-match":
                    summary = app.db.auto_match_proxies()
                    self._send_json({"ok": True, **summary})
                    return

                if path.startswith("/api/accounts/") and path.endswith("/launch"):
                    aid = int(path.split("/")[3])
                    res = app.browser.launch_account(aid)
                    self._send_json(res)
                    return

                if path.startswith("/api/accounts/") and path.endswith("/stop"):
                    aid = int(path.split("/")[3])
                    stopped = app.browser.stop_account(aid)
                    self._send_json({"ok": True, "stopped": stopped})
                    return

                if path == "/api/publish/start":
                    res = app.publisher.start_batch(
                        account_ids=[int(x) for x in body.get("account_ids", [])],
                        title=str(body.get("title", "")),
                        body=str(body.get("body", "")),
                        tags=str(body.get("tags", "")),
                        media_path=str(body.get("media_path", "")),
                        mode=str(body.get("mode", "draft")),
                        min_delay_sec=int(body.get("min_delay_sec", 15)),
                        max_delay_sec=int(body.get("max_delay_sec", 45)),
                        require_proxy=bool(body.get("require_proxy", True)),
                        per_account_content=body.get("per_account_content") or {},
                    )
                    self._send_json(res)
                    return

                if path == "/api/publish/stop":
                    app.publisher.stop_all()
                    self._send_json({"ok": True})
                    return

                if path == "/api/content/scan":
                    folder = str(body.get("folder", "")).strip()
                    res = scan_content_folder(folder)
                    app.db.set_setting("content_folder", folder)
                    self._send_json({"ok": True, **res})
                    return

                if path == "/api/ai/generate":
                    ids = [int(x) for x in body.get("account_ids", [])]
                    accs = [a for a in (app.db.get_account(i) for i in ids) if a]
                    if not accs:
                        raise ValueError("请先勾选至少一个目标账号")
                    base_url = str(body.get("base_url") or app.db.get_setting("ai_base_url", "")).strip()
                    api_key = str(body.get("api_key") or app.db.get_setting("ai_api_key", "")).strip()
                    model = str(body.get("model") or app.db.get_setting("ai_model", "")).strip()
                    generated = generate_per_account_content(
                        accounts=accs,
                        source_title=str(body.get("source_title", "")),
                        source_text=str(body.get("source_text", "")),
                        base_url=base_url,
                        api_key=api_key,
                        model=model,
                    )
                    self._send_json({"ok": True, "generated": generated})
                    return

                if path == "/api/settings":
                    for k in ("browser_executable", "ai_base_url", "ai_api_key", "ai_model", "content_folder", "extra_extensions"):
                        if k in body:
                            app.db.set_setting(k, str(body[k]).strip())
                    self._send_json({"ok": True})
                    return

                if False:
                    if "browser_executable" in body:
                        app.db.set_setting("browser_executable", str(body["browser_executable"]).strip())
                    self._send_json({"ok": True})
                    return

                self._send_json({"error": "Not Found"}, HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        def do_PUT(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
                if path.startswith("/api/accounts/"):
                    aid = int(path.split("/")[3])
                    ok = app.db.update_account(aid, body)
                    self._send_json({"ok": ok})
                    return
                if path.startswith("/api/proxies/"):
                    pid = int(path.split("/")[3])
                    ok = app.db.update_proxy(pid, body)
                    self._send_json({"ok": ok})
                    return
                self._send_json({"error": "Not Found"}, HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        def do_DELETE(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                if path.startswith("/api/accounts/"):
                    aid = int(path.split("/")[3])
                    app.browser.stop_account(aid)
                    ok = app.db.delete_account(aid)
                    self._send_json({"ok": ok})
                    return
                if path.startswith("/api/proxies/"):
                    pid = int(path.split("/")[3])
                    ok = app.db.delete_proxy(pid)
                    self._send_json({"ok": ok})
                    return
                self._send_json({"error": "Not Found"}, HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    return RequestHandler


def run_server(host: str = "127.0.0.1", port: int = 18888, open_browser: bool = True) -> None:
    app = StudioApp()
    server = ThreadingHTTPServer((host, port), make_handler(app))
    url = f"http://{host}:{port}"
    print(f"[LocalAntiDetectStudio] 已启动控制台: {url}")
    print(f"[LocalAntiDetectStudio] 环境隔离目录: {app.profiles_dir.resolve()}")
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭所有运行中的浏览器环境与本地代理桥...")
        app.browser.stop_all()
        server.server_close()


if __name__ == "__main__":
    port = int(os.environ.get("STUDIO_PORT", "18888"))
    no_open = "--no-browser" in sys.argv
    run_server(port=port, open_browser=not no_open)
