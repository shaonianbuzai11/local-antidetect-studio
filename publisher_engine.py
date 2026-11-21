"""Automated content distribution engine bound to each account's fixed IP and isolated profile."""

from __future__ import annotations

import importlib.util
import random
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from browser_launcher import BrowserManager, detect_browser_executable, write_fingerprint_extension
from db import Database, now_iso
from platform_adapters import get_adapter
from proxy_engine import LocalProxyBridge

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


def is_playwright_available() -> bool:
    return importlib.util.find_spec("playwright") is not None


class PublishTaskManager:
    """Runs staggered multi-account publishing jobs in a background thread."""

    def __init__(self, db: Database, browser_manager: BrowserManager | None = None) -> None:
        self.db = db
        self.browser_manager = browser_manager
        self._lock = threading.Lock()
        self._jobs: list[dict[str, Any]] = []
        self._stop_flag = threading.Event()
        self._worker: threading.Thread | None = None
        self.debug_log_path = self.db.db_path.parent / "publish_debug.log"

    def _log_debug(self, msg: str) -> None:
        line = f"[{now_iso()}] {msg}\n"
        try:
            with self.debug_log_path.open("a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(j) for j in self._jobs]

    def is_running(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    def stop_all(self) -> None:
        self._stop_flag.set()

    def start_batch(
        self,
        account_ids: list[int],
        title: str,
        body: str,
        tags: str,
        media_path: str,
        mode: str = "draft",
        min_delay_sec: int = 15,
        max_delay_sec: int = 45,
        require_proxy: bool = True,
        per_account_content: dict[int, dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        if self.is_running():
            raise RuntimeError("当前已有分发任务正在运行，请等待完成或先停止。")
        if not is_playwright_available():
            raise RuntimeError("自动分发需要安装 playwright，请在终端运行: python -m pip install playwright")
        if not account_ids:
            raise ValueError("请至少选择一个要分发的账号")

        media = media_path.strip()
        if media and not Path(media).is_file():
            raise FileNotFoundError(f"找不到要上传的本地文件: {media}")

        self._stop_flag.clear()
        jobs: list[dict[str, Any]] = []
        for aid in account_ids:
            acc = self.db.get_account(aid)
            if not acc:
                continue
            proxy = self.db.get_proxy(acc["proxy_id"]) if acc.get("proxy_id") else None
            if require_proxy and not proxy:
                jobs.append({
                    "account_id": aid,
                    "account_name": acc["name"],
                    "platform": acc["platform"],
                    "proxy_label": "未绑定",
                    "status": "skipped",
                    "message": "已开启「强制固定IP」，该账号未绑定代理已跳过",
                    "updated_at": now_iso(),
                })
                continue
            jobs.append({
                "account_id": aid,
                "account_name": acc["name"],
                "platform": acc["platform"],
                "proxy_label": f"{proxy['name']} ({proxy.get('exit_ip') or proxy['host']})" if proxy else "直连",
                "status": "pending",
                "message": "排队等待中",
                "updated_at": now_iso(),
            })

        with self._lock:
            self._jobs = jobs

        self._worker = threading.Thread(
            target=self._run_worker,
            args=(title, body, tags, media, mode, min_delay_sec, max_delay_sec, per_account_content or {}),
            daemon=True,
        )
        self._worker.start()
        return {"ok": True, "queued": len([j for j in jobs if j["status"] == "pending"])}

    def _update_job(self, account_id: int, status: str, message: str) -> None:
        self._log_debug(f"account={account_id} status={status} msg={message}")
        with self._lock:
            for j in self._jobs:
                if j["account_id"] == account_id:
                    j["status"] = status
                    j["message"] = message
                    j["updated_at"] = now_iso()
                    break

    @staticmethod
    def _pick_file_input(page: Any, selectors: list[str], is_image: bool) -> Any | None:
        if is_image:
            for img_sel in ('input[type="file"][accept*="image"]', 'input[type="file"][accept*=".jpg"]', 'input[type="file"][accept*=".png"]'):
                loc = page.locator(img_sel)
                if loc.count() > 0:
                    return loc.last
        for sel in selectors:
            loc = page.locator(sel)
            cnt = loc.count()
            if cnt > 0:
                return loc.last if (is_image and cnt > 1) else loc.first
        return None

    def _run_worker(
        self,
        title: str,
        body: str,
        tags: str,
        media_path: str,
        mode: str,
        min_delay: int,
        max_delay: int,
        per_account_content: dict[int, dict[str, str]],
    ) -> None:
        from playwright.sync_api import sync_playwright  # type: ignore

        pending_ids = [j["account_id"] for j in self.list_jobs() if j["status"] == "pending"]
        custom_exe = self.db.get_setting("browser_executable", "")
        executable = detect_browser_executable(custom_exe)

        default_title = title.strip()
        default_body = body.strip()
        default_tags = tags.strip()
        is_img = bool(media_path) and Path(media_path).suffix.lower() in IMAGE_EXTS

        for idx, aid in enumerate(pending_ids):
            if self._stop_flag.is_set():
                self._update_job(aid, "stopped", "用户手动终止任务")
                continue

            acc = self.db.get_account(aid)
            if not acc:
                continue
            proxy = self.db.get_proxy(acc["proxy_id"]) if acc.get("proxy_id") else None
            bridge: LocalProxyBridge | None = None
            proxy_server = ""

            try:
                # Ensure no manual browser window holds a SingletonLock on this profile_dir
                if self.browser_manager:
                    self.browser_manager.stop_account(aid)

                self._update_job(aid, "running", "正在启动固定 IP 隔离环境...")
                if proxy:
                    bridge = LocalProxyBridge(proxy)
                    local_port = bridge.start()
                    proxy_server = f"http://127.0.0.1:{local_port}"

                ext_dir = write_fingerprint_extension(acc)
                adapter = get_adapter(acc["platform"])
                override = per_account_content.get(aid) or per_account_content.get(str(aid)) or {}
                use_title = (override.get("title") or default_title).strip()
                use_body = (override.get("body") or default_body).strip()
                use_tags = (override.get("tags") or default_tags).strip()
                full_body = f"{use_body}\n{use_tags}".strip() if use_tags else use_body

                ext_paths = [str(ext_dir)]
                for ep in self.db.get_setting("extra_extensions", "").replace(";", ",").split(","):
                    ep = ep.strip().strip('"')
                    if ep and Path(ep).exists():
                        ext_paths.append(ep)

                args = [
                    f"--lang={acc.get('locale') or 'en-US'}",
                    f"--load-extension={','.join(ext_paths)}",
                    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                    "--no-first-run",
                    "--no-default-browser-check",
                ]

                with sync_playwright() as p:
                    launch_kwargs: dict[str, Any] = {
                        "user_data_dir": acc["profile_dir"],
                        "headless": False,
                        "args": args,
                        "locale": acc.get("locale") or "en-US",
                        "timezone_id": acc.get("timezone") or "America/New_York",
                    }
                    if executable:
                        launch_kwargs["executable_path"] = executable
                    if proxy_server:
                        launch_kwargs["proxy"] = {"server": proxy_server}

                    context = p.chromium.launch_persistent_context(**launch_kwargs)
                    page = context.pages[0] if context.pages else context.new_page()
                    self._update_job(aid, "running", f"正在打开发布页: {adapter.publish_url}")
                    page.goto(adapter.publish_url, timeout=45000)
                    page.wait_for_timeout(3500)

                    # 1. Upload file if provided (auto-switch to 图文 tab for image files on 小红书)
                    if media_path and adapter.file_input_selectors:
                        if acc["platform"] == "小红书" and is_img:
                            self._update_job(aid, "running", "检测到图片素材，正在切换小红书「上传图文」标签...")
                            img_tab = page.get_by_text("上传图文", exact=True).first
                            if img_tab.count() > 0:
                                img_tab.click()
                                page.wait_for_timeout(2000)

                        self._update_job(aid, "running", "正在上传媒体文件...")
                        file_loc = self._pick_file_input(page, adapter.file_input_selectors, is_img)
                        if file_loc is not None:
                            file_loc.set_input_files(media_path)
                            page.wait_for_timeout(6000)
                        else:
                            self._update_job(aid, "running", "未找到上传控件（可能尚未登录），请检查弹出的窗口")

                    # 2. Fill title
                    if use_title and adapter.title_selectors:
                        for sel in adapter.title_selectors:
                            loc = page.locator(sel).first
                            if loc.count() > 0 and loc.is_visible():
                                loc.click()
                                loc.fill(use_title)
                                break

                    # 3. Fill body/caption
                    if full_body and adapter.body_selectors:
                        for sel in adapter.body_selectors:
                            loc = page.locator(sel).first
                            if loc.count() > 0 and loc.is_visible():
                                loc.click()
                                page.keyboard.type(full_body, delay=15)
                                break

                    # 4. Draft vs Publish
                    action_msg = "已填充完成（请直接在浏览器内确认，关闭窗口或等待60秒后自动继续）"
                    if mode == "draft" and adapter.draft_btn_selectors:
                        for sel in adapter.draft_btn_selectors:
                            btn = page.locator(sel).first
                            if btn.count() > 0 and btn.is_visible():
                                btn.click()
                                page.wait_for_timeout(2500)
                                action_msg = "已自动填充并触发存草稿（窗口保留60秒供核对，可手动提前关闭）"
                                break
                    elif mode == "publish" and adapter.publish_btn_selectors:
                        for sel in adapter.publish_btn_selectors:
                            btn = page.locator(sel).first
                            if btn.count() > 0 and btn.is_visible():
                                btn.click()
                                page.wait_for_timeout(3000)
                                action_msg = "已触发自动发布（窗口保留30秒供核对验证码）"
                                break

                    self._update_job(aid, "running", action_msg)
                    wait_limit = 60 if mode == "draft" else 30
                    for _ in range(wait_limit):
                        if self._stop_flag.is_set() or page.is_closed():
                            break
                        page.wait_for_timeout(1000)
                    try:
                        context.close()
                    except Exception:
                        pass

                self.db.add_launch_log(
                    aid, acc["name"], proxy["id"] if proxy else None,
                    proxy["name"] if proxy else "直连",
                    proxy.get("exit_ip", "") if proxy else "",
                    "published", action_msg,
                )
                self._update_job(aid, "done", action_msg)

            except Exception as exc:
                self._log_debug(f"account={aid} TRACEBACK:\n{traceback.format_exc()}")
                self._update_job(aid, "error", f"执行异常: {exc}")
            finally:
                if bridge:
                    bridge.stop()

            if idx < len(pending_ids) - 1 and not self._stop_flag.is_set():
                wait_s = random.randint(max(1, min_delay), max(min_delay, max_delay))
                self._update_job(pending_ids[idx + 1], "pending", f"错峰冷却中 ({wait_s}s)...")
                for _ in range(wait_s):
                    if self._stop_flag.is_set():
                        break
                    time.sleep(1)
