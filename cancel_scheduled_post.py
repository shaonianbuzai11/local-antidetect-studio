# -*- coding: utf-8 -*-
"""取消视频号「定时发表」— 平台原生定时只能回平台后台删，本机队列删不掉。

用法：
    python cancel_scheduled_post.py                 # 列出所有视频号账号里还没到点的定时条目（只读）
    python cancel_scheduled_post.py 16              # 只看账号 16
    python cancel_scheduled_post.py 16 --confirm    # 真删（会弹平台确认框并点「确定」）

说明：
- 只处理列表里状态为「将于 X 年 X 月 X 日 HH:MM 发表」的条目，**已发表的内容不会碰**。
- 删除前会先抢占 profile（关掉占着该账号目录的浏览器窗口），否则 Chrome 会把命令
  转发给已有实例再退出，Playwright 拿到空壳 context，点什么都没反应。
- 每个账号会自己开一个窗口、跑完自动关闭；不会影响正在运行的服务。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from browser_launcher import (  # noqa: E402
    detect_browser_executable,
    find_profile_browser_pids,
    close_profile_browser,
)

# 找出「将于…发表」的可见叶子节点（内容在 wujie 微前端的 shadow DOM 里，
# 普通 querySelector 查不到，必须逐层穿 shadowRoot）
JS_COUNT_PENDING = """() => {
  const out = [];
  const walk = (root) => {
    root.querySelectorAll('*').forEach((el) => {
      if (el.shadowRoot) walk(el.shadowRoot);
      if (el.children.length === 0) {
        const t = (el.textContent || '').trim();
        if (t.includes('将于') && t.includes('发表') && t.length < 60) {
          const r = el.getBoundingClientRect();
          if (r.width > 0 && r.height > 0) out.push(t);
        }
      }
    });
  };
  walk(document);
  return out;
}"""

JS_DIALOG_TEXT = """() => {
  const out = [];
  const walk = (root) => {
    root.querySelectorAll('*').forEach((el) => {
      if (el.shadowRoot) walk(el.shadowRoot);
      const cls = String(el.className || '');
      if (/weui-desktop-dialog|dialog__wrp|dialog__body/i.test(cls)) {
        const r = el.getBoundingClientRect();
        const t = (el.innerText || '').trim();
        if (r.width > 100 && r.height > 40 && t) out.push(t.slice(0, 200));
      }
    });
  };
  walk(document);
  return out;
}"""

JS_CONFIRM_POS = """() => {
  const out = [];
  const walk = (root) => {
    root.querySelectorAll('*').forEach((el) => {
      if (el.shadowRoot) walk(el.shadowRoot);
      if (el.children.length === 0) {
        const t = (el.textContent || '').trim();
        if (t === '确定') {
          const r = el.getBoundingClientRect();
          if (r.width > 10 && r.height > 8) {
            out.push({x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2)});
          }
        }
      }
    });
  };
  walk(document);
  return out;
}"""


def _load_account(conn: sqlite3.Connection, aid: int) -> dict:
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
    return dict(row) if row else {}


def _prepare_profile(profile_dir: str) -> None:
    """抢占 profile：关掉占着它的浏览器，再清掉 Singleton* 残留。"""
    occupied = find_profile_browser_pids(profile_dir)
    if occupied:
        print("    profile 被占用，先关闭 pids=%s" % occupied)
        close_profile_browser(profile_dir)
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        p = Path(profile_dir) / name
        if p.exists() or p.is_symlink():
            try:
                p.unlink()
            except OSError:
                pass


def handle_account(acc: dict, confirm: bool) -> int:
    """返回剩余定时条目数；-1 表示无法判断（通常是掉登录）。"""
    from playwright.sync_api import sync_playwright

    profile = acc["profile_dir"]
    _prepare_profile(profile)

    ext_dir = BASE_DIR / "data" / "_fp_guard"
    args = [
        "--lang=zh-CN",
        f"--disable-extensions-except={ext_dir}",
        f"--load-extension={ext_dir}",
        # 挡住迈克菲这类外部注入扩展：它的「已添加扩展程序」气泡属于浏览器 UI 层，
        # 不在页面 DOM 里，Playwright 既选不中也检测不到遮挡，会导致点击静默落空。
        "--disable-external-extensions",
        "--disable-component-extensions-with-background-pages",
        "--disable-default-apps",
        "--no-first-run",
        "--no-default-browser-check",
        "--window-size=1680,1000",
    ]
    kwargs = {
        "user_data_dir": profile,
        "headless": False,
        "args": args,
        "locale": "zh-CN",
        "timezone_id": "Asia/Shanghai",
        # 列表右侧的删除图标在 x≈1538，窗口窄了会被裁到视口外，点不中。
        "viewport": {"width": 1660, "height": 940},
    }
    exe = detect_browser_executable("")
    if exe:
        kwargs["executable_path"] = exe

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(**kwargs)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(
            "https://channels.weixin.qq.com/platform/post/list",
            wait_until="domcontentloaded",
            timeout=60000,
        )
        time.sleep(10)

        if page.evaluate("() => (document.body.innerText||'').includes('登录视频号助手')"):
            print("    !! 该账号已掉登录，需要先扫码登录：请在工具里点「打开浏览器」扫一次码")
            ctx.close()
            return -1

        for rnd in range(4):
            items = page.evaluate(JS_COUNT_PENDING)
            if not items:
                print("    定时条目：0（干净）")
                ctx.close()
                return 0
            print("    第 %d 轮，发现 %d 条：" % (rnd + 1, len(items)))
            for t in items:
                print("      -", t)
            if not confirm:
                ctx.close()
                return len(items)

            row = page.locator(".post-feed-item").filter(has_text="将于").first
            row.hover()
            time.sleep(1.2)
            # 一行里有两个操作：修改并重新发表 / 删除，删除是第二个 opr-item-wrap。
            # 注意要点里面的 .opr-item（svg 的父层），点下面那行小字 action-content 没有处理函数。
            row.locator(".opr-item-wrap").nth(1).locator(".opr-item").click(timeout=10000)
            time.sleep(2.5)

            dialogs = page.evaluate(JS_DIALOG_TEXT)
            if not dialogs:
                print("    !! 没弹出确认框，停止（避免误点）")
                ctx.close()
                return len(items)
            print("    确认框:", dialogs[0].replace("\n", " / "))

            positions = page.evaluate(JS_CONFIRM_POS)
            if not positions:
                print("    !! 没找到「确定」按钮，停止")
                ctx.close()
                return len(items)
            page.mouse.click(positions[-1]["x"], positions[-1]["y"])
            time.sleep(4)

            after = page.evaluate(JS_COUNT_PENDING)
            print("    删除后剩余：%d 条" % len(after))
            if len(after) >= len(items):
                print("    !! 数量没减少，停止以免反复点击")
                ctx.close()
                return len(after)

        left = page.evaluate(JS_COUNT_PENDING)
        ctx.close()
        return len(left)


def main() -> int:
    ap = argparse.ArgumentParser(description="取消视频号平台原生定时发表")
    ap.add_argument("account_id", nargs="?", type=int, help="账号 id；不填则检查所有视频号账号")
    ap.add_argument("--confirm", action="store_true", help="真正执行删除（默认只列出）")
    a = ap.parse_args()

    conn = sqlite3.connect(str(BASE_DIR / "data" / "studio.db"))
    conn.row_factory = sqlite3.Row
    if a.account_id:
        rows = list(conn.execute("SELECT * FROM accounts WHERE id=?", (a.account_id,)))
    else:
        rows = list(conn.execute("SELECT * FROM accounts WHERE platform LIKE '%视频号%'"))
    if not rows:
        print("没找到视频号账号")
        return 1

    code = 0
    for r in rows:
        acc = dict(r)
        print("\n=== 账号 %s %s ===" % (acc["id"], acc["name"]))
        left = handle_account(acc, a.confirm)
        if left == -1:
            code = 2
        elif left > 0:
            code = 3 if a.confirm else 0

    print("\n完成。说明：")
    print("  退出码 0 = 已清空（或仅列出）")
    print("  退出码 2 = 有账号掉登录，需扫码后再跑")
    print("  退出码 3 = 仍有余留条目")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
