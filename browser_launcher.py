"""Isolated browser profile launcher with per-account fingerprint & proxy binding."""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any

from db import Database, now_iso
from proxy_engine import LocalProxyBridge

DEFAULT_UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
]


def detect_browser_executable(custom_path: str = "") -> str | None:
    """Find Chrome, Edge, or Chromium executable on Windows, macOS, or Linux."""
    if custom_path and Path(custom_path).is_file():
        return custom_path

    system = platform.system()
    candidates: list[str] = []

    if system == "Windows":
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        prog_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        candidates.extend(
            [
                os.path.join(prog_files, r"Google\Chrome\Application\chrome.exe"),
                os.path.join(prog_x86, r"Google\Chrome\Application\chrome.exe"),
                os.path.join(local_app, r"Google\Chrome\Application\chrome.exe"),
                os.path.join(prog_x86, r"Microsoft\Edge\Application\msedge.exe"),
                os.path.join(prog_files, r"Microsoft\Edge\Application\msedge.exe"),
            ]
        )
    elif system == "Darwin":
        candidates.extend(
            [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
            ]
        )
    else:
        for cmd in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
            found = shutil.which(cmd)
            if found:
                candidates.append(found)

    for path in candidates:
        if path and Path(path).is_file():
            return path
    return None


def write_fingerprint_extension(account: dict[str, Any]) -> Path:
    """Generate a lightweight MV3 extension in the profile folder to enforce timezone/locale/screen consistency."""
    ext_dir = Path(account["profile_dir"]) / "_fp_guard"
    ext_dir.mkdir(parents=True, exist_ok=True)

    tz = account.get("timezone") or "America/New_York"
    locale = account.get("locale") or "en-US"
    lang_short = locale.split("-")[0]
    res = account.get("screen_res") or "1440x900"
    try:
        w, h = [int(x) for x in res.lower().split("x", 1)]
    except Exception:
        w, h = 1440, 900

    seed = account.get("fingerprint_seed") or "default"

    manifest = {
        "manifest_version": 3,
        "name": "Environment Consistency Guard",
        "version": "1.0.0",
        "description": "Pins timezone, language, and deterministic device parameters per account profile.",
        "content_scripts": [
            {
                "matches": ["<all_urls>"],
                "js": ["guard.js"],
                "run_at": "document_start",
                "world": "MAIN",
                "all_frames": True,
            }
        ],
    }

    guard_js = f"""(() => {{
  const TARGET_TZ = {json.dumps(tz)};
  const TARGET_LOCALE = {json.dumps(locale)};
  const TARGET_LANGS = {json.dumps([locale, lang_short])};
  const TARGET_W = {w};
  const TARGET_H = {h};
  const SEED = {json.dumps(seed)};

  try {{
    const origDTF = Intl.DateTimeFormat;
    const patchedDTF = function(locales, options) {{
      const opts = Object.assign({{}}, options || {{}});
      if (!opts.timeZone) opts.timeZone = TARGET_TZ;
      return new origDTF(locales || TARGET_LOCALE, opts);
    }};
    patchedDTF.prototype = origDTF.prototype;
    patchedDTF.supportedLocalesOf = origDTF.supportedLocalesOf.bind(origDTF);
    Object.defineProperty(Intl, "DateTimeFormat", {{ value: patchedDTF, configurable: true }});
  }} catch (e) {{}}

  try {{
    Object.defineProperty(navigator, "language", {{ get: () => TARGET_LOCALE, configurable: true }});
    Object.defineProperty(navigator, "languages", {{ get: () => TARGET_LANGS, configurable: true }});
    Object.defineProperty(navigator, "webdriver", {{ get: () => false, configurable: true }});
  }} catch (e) {{}}

  try {{
    Object.defineProperty(screen, "width", {{ get: () => TARGET_W, configurable: true }});
    Object.defineProperty(screen, "height", {{ get: () => TARGET_H, configurable: true }});
    Object.defineProperty(screen, "availWidth", {{ get: () => TARGET_W, configurable: true }});
    Object.defineProperty(screen, "availHeight", {{ get: () => TARGET_H - 40, configurable: true }});
  }} catch (e) {{}}

  // Deterministic subtle canvas noise per profile seed
  try {{
    let hash = 0;
    for (let i = 0; i < SEED.length; i++) hash = ((hash << 5) - hash + SEED.charCodeAt(i)) | 0;
    const shift = (Math.abs(hash) % 3) + 1;
    const origToDataURL = HTMLCanvasElement.prototype.toDataURL;
    HTMLCanvasElement.prototype.toDataURL = function() {{
      try {{
        const ctx = this.getContext("2d");
        if (ctx && this.width > 0 && this.height > 0) {{
          const img = ctx.getImageData(0, 0, 1, 1);
          img.data[0] = (img.data[0] + shift) % 256;
          ctx.putImageData(img, 0, 0);
        }}
      }} catch (e) {{}}
      return origToDataURL.apply(this, arguments);
    }};
  }} catch (e) {{}}
}})();
"""
    (ext_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (ext_dir / "guard.js").write_text(guard_js, encoding="utf-8")
    return ext_dir


class BrowserManager:
    """Manages active isolated browser processes and their local proxy bridges."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._sessions: dict[int, dict[str, Any]] = {}

    def get_running_ids(self) -> list[int]:
        active: list[int] = []
        stale: list[int] = []
        for acc_id, sess in self._sessions.items():
            proc: subprocess.Popen[bytes] = sess["process"]
            if proc.poll() is None:
                active.append(acc_id)
            else:
                stale.append(acc_id)
        for acc_id in stale:
            self._cleanup_session(acc_id)
        return active

    def build_launch_command(
        self,
        account: dict[str, Any],
        executable: str,
        proxy_arg: str = "",
        ext_dir: Path | None = None,
    ) -> list[str]:
        res = (account.get("screen_res") or "1440x900").lower().replace("x", ",")
        locale = account.get("locale") or "en-US"
        ua = (account.get("user_agent") or "").strip()

        cmd = [
            executable,
            f"--user-data-dir={account['profile_dir']}",
            f"--window-size={res}",
            f"--lang={locale}",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        if ua:
            cmd.append(f"--user-agent={ua}")

        if account.get("webrtc_mode", "disable_non_proxied_udp") == "disable_non_proxied_udp":
            cmd.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")

        if proxy_arg:
            cmd.append(f"--proxy-server={proxy_arg}")
        else:
            cmd.append("--no-proxy-server")

        ext_paths: list[str] = []
        if ext_dir is not None:
            ext_paths.append(str(ext_dir))
        extra_exts = self.db.get_setting("extra_extensions", "")
        for p in extra_exts.replace(";", ",").split(","):
            p = p.strip().strip('"')
            if p and Path(p).exists():
                ext_paths.append(p)
        if ext_paths:
            cmd.append(f"--load-extension={','.join(ext_paths)}")

        target_url = (account.get("target_url") or "").strip() or "https://whoer.net/"
        cmd.append(target_url)
        return cmd

    def launch_account(self, account_id: int) -> dict[str, Any]:
        running = self.get_running_ids()
        if account_id in running:
            return {"ok": True, "already_running": True, "pid": self._sessions[account_id]["process"].pid}

        account = self.db.get_account(account_id)
        if not account:
            raise ValueError("找不到指定账号")

        custom_path = self.db.get_setting("browser_executable", "")
        executable = detect_browser_executable(custom_path)
        if not executable:
            raise RuntimeError("未检测到本机 Chrome 或 Edge 浏览器，请在「系统设置」中手动指定浏览器可执行文件路径。")

        proxy = self.db.get_proxy(account["proxy_id"]) if account.get("proxy_id") else None
        bridge: LocalProxyBridge | None = None
        proxy_arg = ""
        proxy_label = "直连 (未绑定代理)"
        exit_ip = ""

        if proxy:
            proxy_label = f"{proxy['name']} ({proxy['protocol']}://{proxy['host']}:{proxy['port']})"
            exit_ip = proxy.get("exit_ip") or ""
            needs_bridge = bool(proxy.get("username") or proxy.get("password") or proxy["protocol"].lower() == "socks5")
            if needs_bridge:
                bridge = LocalProxyBridge(proxy)
                local_port = bridge.start()
                proxy_arg = f"http://127.0.0.1:{local_port}"
            else:
                proxy_arg = f"{proxy['protocol']}://{proxy['host']}:{proxy['port']}"

        ext_dir = write_fingerprint_extension(account)
        cmd = self.build_launch_command(account, executable, proxy_arg=proxy_arg, ext_dir=ext_dir)

        env = os.environ.copy()
        if account.get("timezone"):
            env["TZ"] = account["timezone"]

        try:
            proc = subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            if bridge:
                bridge.stop()
            self.db.add_launch_log(
                account_id, account["name"], proxy["id"] if proxy else None,
                proxy_label, exit_ip, "failed", str(exc)
            )
            raise

        self._sessions[account_id] = {"process": proc, "bridge": bridge}
        self.db.update_account(account_id, {"last_launched_at": now_iso()})
        self.db.add_launch_log(
            account_id, account["name"], proxy["id"] if proxy else None,
            proxy_label, exit_ip, "launched", f"PID={proc.pid}, proxy={proxy_arg or 'direct'}"
        )
        return {"ok": True, "pid": proc.pid, "proxy_arg": proxy_arg or "direct"}

    def stop_account(self, account_id: int) -> bool:
        sess = self._sessions.get(account_id)
        if not sess:
            return False
        proc: subprocess.Popen[bytes] = sess["process"]
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        self._cleanup_session(account_id)
        return True

    def stop_all(self) -> None:
        for acc_id in list(self._sessions.keys()):
            self.stop_account(acc_id)

    def _cleanup_session(self, account_id: int) -> None:
        sess = self._sessions.pop(account_id, None)
        if sess and sess.get("bridge"):
            sess["bridge"].stop()
