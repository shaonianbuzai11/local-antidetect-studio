"""T04 DOM 选择器探针：打开平台创作者后台，dump 可交互元素并输出候选选择器。

本工具仅供用户在自己本机手动校准选择器使用，**只读探测**：不会填写表单、
不会点击任何发布/草稿按钮。用法示例：

    python tools/probe_selectors.py --platform 小红书 --account-id 8 --wait 8

输出包含人类可读表格与一段可直接粘贴到 config/platform_selectors.json 的 JSON 片段。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from browser_launcher import detect_browser_executable
from db import Database
from platform_adapters import PLATFORM_ADAPTERS, get_adapter
from proxy_engine import LocalProxyBridge

EXIT_OK = 0
EXIT_INVALID_PLATFORM = 2
EXIT_NO_ACCOUNT = 3
EXIT_FAILURE = 1

GROUPS: tuple[str, ...] = (
    "file_input_selectors",
    "title_selectors",
    "body_selectors",
    "draft_btn_selectors",
    "publish_btn_selectors",
    "tab_switch_selectors",
)

BUCKET_TO_GROUP: dict[str, str] = {
    "file": "file_input_selectors",
    "title": "title_selectors",
    "body": "body_selectors",
    "draft": "draft_btn_selectors",
    "publish": "publish_btn_selectors",
    "tab": "tab_switch_selectors",
}

_LOGIN_HINTS: tuple[str, ...] = ("login", "passport", "signin", "sign-in", "登录")

# 在页面上下文里一次性 dump 所有可交互元素；不修改页面状态。
DUMP_JS = """() => Array.from(document.querySelectorAll(
  'input, textarea, button, select, [contenteditable="true"], [role="button"], a'
)).map((el, idx) => {
  const attr = (name) => String(el.getAttribute(name) || '').trim();
  const rect = el.getBoundingClientRect();
  const style = window.getComputedStyle(el);
  return {
    index: idx,
    tag: el.tagName.toLowerCase(),
    type: attr('type'),
    placeholder: attr('placeholder'),
    aria_label: attr('aria-label'),
    id: attr('id'),
    name: attr('name'),
    class: attr('class').slice(0, 120),
    text: String(el.innerText || el.textContent || '').trim().slice(0, 80),
    accept: attr('accept'),
    role: attr('role'),
    data_testid: attr('data-testid'),
    outer_html: el.outerHTML.slice(0, 200),
    visible: !!(rect.width && rect.height && style.visibility !== 'hidden' && style.display !== 'none')
  };
})"""


# ---------------------------------------------------------------------------
# 纯函数：候选选择器与启发式归类（便于单元测试）
# ---------------------------------------------------------------------------
def _value(element: dict[str, Any], key: str) -> str:
    """安全读取元素属性并转为去空白字符串。"""
    return str(element.get(key) or "").strip()


def _css_quote(value: str) -> str:
    """转义 CSS 属性选择器里的直引号与反斜杠。"""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def candidate_selectors(element: dict[str, Any], class_unique: bool = False) -> list[str]:
    """按优先级为一个元素生成最多 3 个 Playwright 候选选择器。

    优先级：id → data-testid → aria-label → placeholder → text → name → class。
    """
    candidates: list[str] = []

    element_id = _value(element, "id")
    if element_id:
        candidates.append(f"#{element_id}")

    testid = _value(element, "data_testid")
    if testid:
        candidates.append(f'[data-testid="{_css_quote(testid)}"]')

    aria_label = _value(element, "aria_label")
    if aria_label:
        candidates.append(f'[aria-label="{_css_quote(aria_label)}"]')

    placeholder = _value(element, "placeholder")
    if placeholder:
        candidates.append(f'[placeholder*="{_css_quote(placeholder)}"]')

    text = _value(element, "text")
    if text:
        tag = _value(element, "tag")
        candidates.append(
            f'button:has-text("{_css_quote(text)}")' if tag == "button" else f'text="{_css_quote(text)}"'
        )

    name = _value(element, "name")
    if name:
        candidates.append(f'[name="{_css_quote(name)}"]')

    if class_unique:
        class_tokens = [token for token in _value(element, "class").split() if token]
        if class_tokens:
            candidates.append(f".{class_tokens[-1]}")

    return candidates[:3]


def classify_element(element: dict[str, Any]) -> str:
    """用关键词对元素做 file/title/body/draft/publish/tab 六类启发式归类。"""
    tag = _value(element, "tag")
    element_type = _value(element, "type").lower()
    accept = _value(element, "accept").lower()
    text = _value(element, "text").lower()
    label = _value(element, "aria_label").lower()
    placeholder = _value(element, "placeholder").lower()
    element_id = _value(element, "id").lower()
    name = _value(element, "name").lower()
    keyword = f"{text} {label} {placeholder} {element_id} {name}"

    if any(word in keyword for word in ("图文", "切换标签", "标签页", "tab", "切换")):
        return "tab"
    if element_type == "file" or "image" in accept or "video" in accept:
        return "file"
    if any(word in keyword for word in ("上传", "文件", "upload", "file", "图片", "视频")):
        return "file"
    if any(word in keyword for word in ("标题", "title", "subject")):
        return "title"
    if any(word in keyword for word in ("草稿", "暂存", "draft", "save")):
        return "draft"
    if any(word in keyword for word in ("发布", "投稿", "发表", "发送", "publish", "submit", "post")):
        return "publish"
    if (
        tag in {"textarea", "select"}
        or _value(element, "class").find("contenteditable") >= 0
        or any(word in keyword for word in ("正文", "描述", "内容", "文案", "body", "caption", "description"))
    ):
        return "body"
    return "other"


def build_selector_snippet(elements: list[dict[str, Any]]) -> dict[str, list[str]]:
    """把 dump 出的元素转换为可直接粘贴的六组选择器片段。"""
    result: dict[str, list[str]] = {group: [] for group in GROUPS}
    class_counts: Counter[str] = Counter()
    for element in elements:
        for token in _value(element, "class").split():
            if token:
                class_counts[token] += 1

    for element in elements:
        group = BUCKET_TO_GROUP.get(classify_element(element))
        if not group:
            continue
        tokens = [token for token in _value(element, "class").split() if token]
        unique_class = bool(tokens) and class_counts[tokens[-1]] == 1
        for candidate in candidate_selectors(element, class_unique=unique_class):
            if candidate and candidate not in result[group]:
                result[group].append(candidate)
    return result


def format_table(elements: list[dict[str, Any]]) -> str:
    """生成人类可读的元素清单。"""
    lines = [f"{'序号':<5}{'归类':<9}{'标签':<10}{'关键属性':<34}候选选择器"]
    for element in elements:
        bucket = classify_element(element)
        attrs = " ".join(
            part for part in (
                f"#{_value(element, 'id')}" if _value(element, "id") else "",
                f"placeholder={_value(element, 'placeholder')}" if _value(element, "placeholder") else "",
                f"aria={_value(element, 'aria_label')}" if _value(element, "aria_label") else "",
                f"text={_value(element, 'text')}" if _value(element, "text") else "",
            ) if part
        )[:34]
        candidates = " | ".join(candidate_selectors(element)[:2])
        lines.append(
            f"{_value(element, 'index') or '-':<5}{bucket:<9}{_value(element, 'tag') or '-':<10}"
            f"{attrs:<34}{candidates}"
        )
    return "\n".join(lines)


def format_snippet(snippet: dict[str, list[str]]) -> str:
    """输出可直接粘贴的 JSON 片段（UTF-8 中文原样）。"""
    return json.dumps(snippet, ensure_ascii=False, indent=2)


def analyze_elements(elements: list[dict[str, Any]]) -> tuple[str, dict[str, list[str]]]:
    """dump 结果 → (表格文本, 六组选择器片段)。"""
    return format_table(elements), build_selector_snippet(elements)


def dump_elements(page: Any) -> list[dict[str, Any]]:
    """在一次 page.evaluate 调用里取出全部可交互元素属性。"""
    data = page.evaluate(DUMP_JS)
    if not isinstance(data, list):
        raise RuntimeError("页面元素 dump 结果不是数组")
    return [item for item in data if isinstance(item, dict)]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    """构造 argparse 解析器。"""
    parser = argparse.ArgumentParser(
        description="平台 DOM 选择器探针（只读探测，不填写、不点击发布按钮）"
    )
    parser.add_argument("--platform", required=True, help="平台名，必须与 PLATFORM_ADAPTERS 的 key 精确匹配")
    parser.add_argument("--account-id", type=int, default=None, help="指定账号 ID；不传则取该平台第一个账号")
    headless_group = parser.add_mutually_exclusive_group()
    headless_group.add_argument("--headed", dest="headless", action="store_false", help="有头模式（默认，便于扫码）")
    headless_group.add_argument("--headless", dest="headless", action="store_true", help="无头模式")
    parser.set_defaults(headless=False)
    parser.add_argument("--wait", type=int, default=8, help="goto 后的额外等待秒数（默认 8）")
    parser.add_argument("--url", default="", help="覆盖平台默认后台 URL")
    parser.add_argument("--out", default="", help="把结构化结果写入 JSON 文件；不传则只打印到 stdout")
    parser.add_argument(
        "--prepare", action="store_true",
        help="交互准备模式：goto 后暂停，供你手动切换到目标标签（如小红书「上传图文」）、"
             "上传测试图让表单出现，回车后再抓取；探针本身仍不点击/不填写",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """命令行入口，返回进程退出码。"""
    args = build_parser().parse_args(argv)
    platform = args.platform

    if platform not in PLATFORM_ADAPTERS:
        print(f"错误：未知平台 {platform!r}。", file=sys.stderr)
        print("可用平台：" + "、".join(str(name) for name in PLATFORM_ADAPTERS.keys()), file=sys.stderr)
        return EXIT_INVALID_PLATFORM

    adapter = get_adapter(platform)
    url = args.url.strip() or adapter.publish_url

    database = Database(ROOT / "data" / "studio.db")
    accounts = database.list_accounts()
    if args.account_id is not None:
        account = next((item for item in accounts if item["id"] == args.account_id), None)
    else:
        account = next((item for item in accounts if item["platform"] == platform), None)
    if not account:
        print(f"错误：找不到账号（account_id={args.account_id}, platform={platform}），请先在控制台创建账号。", file=sys.stderr)
        return EXIT_NO_ACCOUNT

    if account.get("platform") != platform:
        print(
            f"警告：账号 {account['name']} 的平台是 {account.get('platform')}，与 --platform {platform} 不一致；"
            "仍借其 profile 探测，请自行核对登录态。",
            file=sys.stderr,
        )

    print("=" * 72)
    print(f"即将用账号「{account['name']} ({account.get('platform')})」的 profile 打开：{url}")
    print("本工具只读探测，不会填写任何表单、不会点击任何发布/草稿按钮。")
    print("如跳转到登录页，请在打开的窗口中扫码登录，完成后回到终端按回车继续。")
    print("=" * 72)

    bridge: LocalProxyBridge | None = None
    try:
        # 代理策略：默认直连。若账号绑定代理，尝试通过 LocalProxyBridge 走其固定 IP。
        proxy_server = ""
        proxy = database.get_proxy(account["proxy_id"]) if account.get("proxy_id") else None
        if proxy:
            try:
                bridge = LocalProxyBridge(proxy)
                proxy_server = f"http://127.0.0.1:{bridge.start()}"
                print(f"已通过账号绑定的代理 {proxy.get('name', '')} 访问（固定 IP）。")
            except Exception as exc:  # noqa: BLE001
                print(f"警告：代理桥启动失败，改为直连：{exc}", file=sys.stderr)
                bridge = None
                proxy_server = ""

        from playwright.sync_api import sync_playwright  # type: ignore

        executable = detect_browser_executable("")
        launch_kwargs: dict[str, Any] = {
            "user_data_dir": account["profile_dir"],
            "headless": bool(args.headless),
            "args": [
                f"--lang={account.get('locale') or 'en-US'}",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--no-first-run",
                "--no-default-browser-check",
            ],
            "locale": account.get("locale") or "en-US",
            "timezone_id": account.get("timezone") or "America/New_York",
        }
        if executable:
            launch_kwargs["executable_path"] = executable
        if proxy_server:
            launch_kwargs["proxy"] = {"server": proxy_server}

        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(**launch_kwargs)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(url, timeout=45000)
                if args.wait > 0:
                    page.wait_for_timeout(args.wait * 1000)
                current_url = str(getattr(page, "url", "") or "")
                if any(hint in current_url.lower() for hint in _LOGIN_HINTS):
                    print(f"检测到可能的登录页：{current_url}")
                    input("请在窗口中完成扫码/登录，完成后按回车继续探测：")

                if args.prepare:
                    print("-" * 72)
                    print("交互准备模式已开启。请在刚才打开的浏览器窗口中手动完成以下操作：")
                    print("  1. 切换到目标标签（如小红书点「上传图文」，而非默认的「上传视频」）")
                    print("  2. 若标题/正文输入框尚未出现，先手动上传一张测试图片让编辑表单展开")
                    print("  3. 保持页面停在你要探测的编辑状态，不要点击发布/存草稿按钮")
                    print("  注意：若操作后弹出新标签页/新窗口，请在那个新页面里完成编辑，再回终端按回车。")
                    input("准备好后回到终端按回车，探针将重新抓取当前页面元素：")
                    # 用户手动操作后给 DOM 一点渲染时间，避免抓到切换前的旧页面
                    if args.wait > 0:
                        page.wait_for_timeout(args.wait * 1000)

                # prepare 模式可能触发新标签页；抓取时重新定位当前活动页并打印诊断
                if args.prepare and context.pages:
                    page = context.pages[-1]
                print(f"[诊断] 本次抓取页面 URL：{getattr(page, 'url', '')}")
                frames = getattr(page, "frames", None) or []
                if len(frames) > 1:
                    print(f"[诊断] 检测到 {len(frames)} 个 frame；若元素异常少，目标表单可能在 iframe 内：")
                    for frame in frames[:8]:
                        print(f"        frame: {getattr(frame, 'url', '')}")

                elements = dump_elements(page)
            finally:
                context.close()

        if not elements:
            print("未找到任何可交互元素，请确认页面是否加载成功或是否需要登录。", file=sys.stderr)
            return EXIT_FAILURE

        table, snippet = analyze_elements(elements)
        print("\n=== 元素清单（归类仅为建议） ===")
        print(table)
        print("\n=== 可粘贴进 config/platform_selectors.json 的片段（请人工核对后再写入） ===")
        print(format_snippet(snippet))
        print("提示：写回配置后无需重启服务，热更新自动生效；也可 POST /api/publish/reload-selectors 手动重载。")

        if args.out:
            output = Path(args.out)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                json.dumps({"platform": platform, "url": url, "elements": elements, "selectors": snippet},
                           ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"结构化结果已写入：{output.resolve()}")
        return EXIT_OK

    except Exception as exc:  # noqa: BLE001
        hint = ""
        if "executable" in str(exc).lower() or "browser" in str(exc).lower():
            hint = "；如未安装 Chrome/Chromium，请先安装或检查 --headed/--headless 参数"
        print(f"探测失败：{exc}{hint}", file=sys.stderr)
        return EXIT_FAILURE
    finally:
        if bridge is not None:
            bridge.stop()


if __name__ == "__main__":
    raise SystemExit(main())
