"""平台选择器配置加载器：外置 JSON 的读取、校验、mtime 热更新与内置兜底。

设计要点：
- 单一事实来源：内置默认字典 ``BUILTIN_ADAPTERS`` 与 JSON 字段契约都在此模块。
- 安全性：JSON 缺失/损坏时整体回退内置字典；字段级非法时逐字段回退内置默认并记 error，
  绝不让一份坏配置使分发功能瘫痪。
- 零竞争：只比较配置文件 ``st_mtime_ns``，不引入缓存失效线程。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from platform_adapters import PlatformAdapter, SelectorRule

logger = logging.getLogger("studio.selector")
logger.addHandler(logging.NullHandler())

CONFIG_RELATIVE_PATH = "config/platform_selectors.json"

SELECTOR_FIELDS: tuple[str, ...] = (
    "file_input_selectors",
    "tab_switch_selectors",
    "title_selectors",
    "body_selectors",
    "draft_btn_selectors",
    "publish_btn_selectors",
    "schedule_submit_selectors",
    "pre_upload_click_selectors",
    "post_upload_click_selectors",
)
INT_FIELDS: tuple[str, ...] = ("max_images", "page_ready_timeout_ms", "upload_settle_ms")

# 定时发布步骤允许的动作；每步形如
#   {"action": "js_click", "value": "shadow:定时"}
#   {"action": "click", "selector": ".confirm"}
#   {"action": "scroll_click", "selector": ".hour-list li:has-text('20')"}  # 先滚到容器中央再点
#   {"action": "set", "selector": ".date", "value": "{datetime}"}
#   {"action": "cdp_click", "value": "定时发布"}   # 穿透闭合 shadow DOM 按文本点按钮
#   {"action": "wait", "ms": 800}
SCHEDULE_ACTIONS: tuple[str, ...] = (
    "js_click", "click", "scroll_click", "set", "cdp_click", "wait", "picker_open"
)

# 定时策略：auto=有原生步骤走原生，否则本机到点触发；native=仅原生；local=强制本机；none=不做定时
SCHEDULE_MODES: tuple[str, ...] = ("auto", "native", "local", "none")


def _now_text() -> str:
    """返回秒级时间戳文本，供 ReloadReport 使用。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def default_config_path() -> Path:
    """返回项目内默认配置文件路径。"""
    return Path(__file__).resolve().parent / CONFIG_RELATIVE_PATH


# ---------------------------------------------------------------------------
# 内置默认配置：从原 platform_adapters.py 迁移，字段值与外置 JSON 初始值一致。
# ---------------------------------------------------------------------------
BUILTIN_ADAPTERS: dict[str, PlatformAdapter] = {
    "TikTok": PlatformAdapter(
        name="TikTok",
        publish_url="https://www.tiktok.com/tiktokstudio/upload",
        file_input_selectors=['input[type="file"]'],
        body_selectors=['div[contenteditable="true"]', 'div.public-DraftEditor-content'],
        draft_btn_selectors=['button:has-text("Save draft")', 'button:has-text("存草稿")'],
        publish_btn_selectors=['button:has-text("Post")', 'button:has-text("发布")'],
        notes="支持视频上传与描述/标签填充",
    ),
    "YouTube": PlatformAdapter(
        name="YouTube",
        publish_url="https://studio.youtube.com/",
        file_input_selectors=['input[type="file"]'],
        title_selectors=['#textbox[aria-label*="title" i]', "#textbox"],
        body_selectors=["#description-textarea #textbox"],
        publish_btn_selectors=["#done-button"],
        notes="YouTube Studio 上传界面",
    ),
    "Instagram": PlatformAdapter(
        name="Instagram",
        publish_url="https://www.instagram.com/",
        file_input_selectors=['input[type="file"]'],
        body_selectors=['textarea[aria-label*="caption" i]', 'div[aria-label*="caption" i][contenteditable="true"]'],
        publish_btn_selectors=['button:has-text("Share")', 'button:has-text("分享")'],
        notes="网页版创建帖子入口",
    ),
    "X (Twitter)": PlatformAdapter(
        name="X (Twitter)",
        publish_url="https://x.com/compose/post",
        file_input_selectors=['input[type="file"]'],
        body_selectors=['div[data-testid="tweetTextarea_0"]'],
        publish_btn_selectors=['button[data-testid="tweetButton"]'],
        notes="图文/视频推文发布",
    ),
    "抖音": PlatformAdapter(
        name="抖音",
        publish_url="https://creator.douyin.com/creator-micro/content/upload",
        file_input_selectors=['input[type="file"]'],
        title_selectors=['input[placeholder*="标题"]', "input.semi-input"],
        body_selectors=['div.zone-container[contenteditable="true"]', 'div[contenteditable="true"]'],
        draft_btn_selectors=['button:has-text("暂存离开")', 'button:has-text("存草稿")'],
        publish_btn_selectors=['button:has-text("发布")'],
        notes="抖音创作者服务平台",
    ),
    "小红书": PlatformAdapter(
        name="小红书",
        publish_url="https://creator.xiaohongshu.com/publish/publish",
        file_input_selectors=['input[type="file"]'],
        title_selectors=['input[placeholder*="填写标题"]', "input.d-text"],
        body_selectors=["div#post-textarea", 'div[contenteditable="true"]'],
        draft_btn_selectors=['button:has-text("暂存离开")'],
        publish_btn_selectors=['button:has-text("发布")'],
        notes="小红书创作服务平台",
    ),
    "Bilibili": PlatformAdapter(
        name="Bilibili",
        publish_url="https://member.bilibili.com/platform/upload/video/frame",
        file_input_selectors=['input[type="file"]'],
        title_selectors=['input[placeholder*="标题"]'],
        body_selectors=['div.ql-editor[contenteditable="true"]', "textarea"],
        draft_btn_selectors=['span:has-text("存草稿")', 'button:has-text("存草稿")'],
        publish_btn_selectors=['span:has-text("立即投稿")', 'button:has-text("立即投稿")'],
        notes="B站创作中心投稿页",
    ),
    "视频号": PlatformAdapter(
        name="视频号",
        publish_url="https://channels.weixin.qq.com/platform/post/create",
        file_input_selectors=['input[type="file"]'],
        body_selectors=['div.input-editor[contenteditable="true"]', 'div[contenteditable="true"]'],
        draft_btn_selectors=['button:has-text("保存草稿")'],
        publish_btn_selectors=['button:has-text("发表")'],
        notes="微信视频号助手（需先扫码登录并保持Cookie）",
    ),
    "公众号": PlatformAdapter(
        name="公众号",
        publish_url="https://mp.weixin.qq.com/",
        title_selectors=["input#title"],
        body_selectors=["div#edui1_iframeholder", 'div[contenteditable="true"]'],
        draft_btn_selectors=['button:has-text("保存为草稿")'],
        publish_btn_selectors=['button:has-text("发表")'],
        notes="微信公众号后台",
    ),
    "知乎": PlatformAdapter(
        name="知乎",
        publish_url="https://zhuanlan.zhihu.com/write",
        title_selectors=['textarea[placeholder*="请输入标题"]'],
        body_selectors=['div.public-DraftEditor-content[contenteditable="true"]'],
        publish_btn_selectors=['button:has-text("发布")'],
        notes="知乎专栏写作页",
    ),
    "微博": PlatformAdapter(
        name="微博",
        publish_url="https://weibo.com/",
        file_input_selectors=['input[type="file"]'],
        body_selectors=['textarea[placeholder*="有什么新鲜事"]'],
        publish_btn_selectors=['button:has-text("发送")'],
        notes="微博网页版发布框",
    ),
    "小宇宙": PlatformAdapter(
        name="小宇宙",
        publish_url="https://podcaster.xiaoyuzhoufm.com/",
        file_input_selectors=['input[type="file"]'],
        title_selectors=['input[placeholder*="标题"]'],
        body_selectors=['div[contenteditable="true"]', "textarea"],
        notes="小宇宙播客创作者后台",
    ),
    "喜马拉雅": PlatformAdapter(
        name="喜马拉雅",
        publish_url="https://studio.ximalaya.com/",
        file_input_selectors=['input[type="file"]'],
        title_selectors=['input[placeholder*="标题"]'],
        body_selectors=["textarea", 'div[contenteditable="true"]'],
        notes="喜马拉雅创作中心",
    ),
    "知识星球": PlatformAdapter(
        name="知识星球",
        publish_url="https://wx.zsxq.com/",
        file_input_selectors=['input[type="file"]'],
        body_selectors=['div[contenteditable="true"]', "textarea"],
        publish_btn_selectors=['button:has-text("发布")'],
        notes="知识星球网页端",
    ),
}

# 未知平台兜底模板；实际返回时用 dataclasses.replace 把 name 改为传入的平台名。
_GENERIC_ADAPTER_TEMPLATE = PlatformAdapter(
    name="通用",
    publish_url="https://whoer.net/",
    file_input_selectors=['input[type="file"]'],
    title_selectors=['input[type="text"]'],
    body_selectors=['div[contenteditable="true"]', "textarea"],
    notes="通用网页适配器",
)


@dataclass(frozen=True)
class ReloadReport:
    """一次配置重载的结果，可直接用 dataclasses.asdict 序列化给前端。"""

    ok: bool
    changed_platforms: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    loaded_at: str = ""


class SelectorConfigLoader:
    """读取并缓存平台选择器配置，支持基于 mtime 的自动热更新。"""

    def __init__(self, config_path: Path) -> None:
        self.config_path = Path(config_path)
        self._mtime_ns: int = -1
        self._cache: dict[str, PlatformAdapter] = {}
        self._loaded_ok: bool = False
        self._errors: list[str] = []
        self.loaded_at: str = ""
        self.reload()

    # -- 公开接口 ---------------------------------------------------------
    @property
    def loaded_ok(self) -> bool:
        """配置文件是否成功读取并解析（字段级回退不影响该标志）。"""
        self._ensure_fresh()
        return self._loaded_ok

    @property
    def errors(self) -> list[str]:
        """最近一次重载的错误列表：含文件读取/解析失败与字段级 schema 校验失败。"""
        self._ensure_fresh()
        return list(self._errors)

    def all_adapters(self) -> dict[str, PlatformAdapter]:
        """返回当前生效的全部平台适配器快照（副本，调用方可安全修改）。"""
        self._ensure_fresh()
        return dict(self._cache)

    def get_adapter(self, platform: str) -> PlatformAdapter:
        """按平台名精确匹配返回适配器；未知平台记 error 并回退通用适配器。

        Args:
            platform: 账号表里的平台名，大小写与空格敏感。

        Returns:
            当前配置对应的 :class:`PlatformAdapter`，或 whoer.net 通用适配器。
        """
        self._ensure_fresh()
        adapter = self._cache.get(platform)
        if adapter is not None:
            return adapter
        return self._fallback_builtin(platform)

    def reload(self) -> ReloadReport:
        """强制重载配置并返回变更报告。

        Returns:
            :class:`ReloadReport`；``changed_platforms`` 包含新增、删除以及
            配置值发生变化的平台名（排序后返回）；``errors`` 同时包含文件级
            读取/解析错误与字段级校验错误；``ok`` 仅表示 JSON 解析成功。
        """
        previous = dict(self._cache)
        errors: list[str] = []
        raw: dict[str, Any] | None = None
        ok = False

        try:
            parsed = json.loads(self.config_path.read_text(encoding="utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("配置文件顶层必须是对象（平台名 -> 配置）")
            raw = parsed
            ok = True
        except FileNotFoundError:
            message = f"配置文件不存在: {self.config_path}，整体回退内置默认配置"
            logger.error(message)
            errors.append(message)
        except (OSError, ValueError) as exc:
            message = f"配置文件读取/解析失败: {exc}，整体回退内置默认配置"
            logger.error(message)
            errors.append(message)

        # 字段级校验错误必须与文件级错误一起回填报告；具体字段回退由 _build_adapter 完成。
        if raw is not None:
            self._validate(raw, errors)

        new_cache: dict[str, PlatformAdapter] = {}
        if raw is None:
            new_cache = dict(BUILTIN_ADAPTERS)
        else:
            for name, cfg in raw.items():
                if not isinstance(name, str) or not isinstance(cfg, dict):
                    continue
                new_cache[name] = self._build_adapter(name, cfg)

        self._cache = new_cache
        self._loaded_ok = ok
        self._errors = errors
        self._mtime_ns = self._current_mtime_ns()
        self.loaded_at = _now_text()

        changed = sorted(
            name
            for name in set(previous) | set(new_cache)
            if name not in previous
            or name not in new_cache
            or previous[name] != new_cache[name]
        )
        return ReloadReport(ok=ok, changed_platforms=changed, errors=errors, loaded_at=self.loaded_at)

    # -- 内部实现 ---------------------------------------------------------
    def _current_mtime_ns(self) -> int:
        """返回配置文件 mtime；文件不存在时返回 -1。"""
        try:
            return self.config_path.stat().st_mtime_ns
        except OSError:
            return -1

    def _ensure_fresh(self) -> None:
        """mtime 变化时自动重建缓存。"""
        if self._current_mtime_ns() != self._mtime_ns:
            self.reload()

    def _fallback_builtin(self, platform: str) -> PlatformAdapter:
        """从内置字典构造兜底适配器；未知平台改用通用模板并记 error。"""
        builtin = BUILTIN_ADAPTERS.get(platform)
        if builtin is not None:
            return builtin
        logger.error(
            "未知平台 %s：配置与内置字典均未命中，回退到 whoer.net 通用适配器（请核对平台名大小写与空格）",
            platform,
        )
        return replace(_GENERIC_ADAPTER_TEMPLATE, name=platform)

    def _validate(self, raw: dict[str, Any], errors: list[str] | None = None) -> bool:
        """校验配置 schema，逐项记录 error；返回是否全部字段合规。

        Args:
            raw: JSON 顶层对象（平台名 -> 配置对象）。
            errors: 可选的输出列表，用于收集与日志相同的校验错误消息，
                使 :meth:`reload` 能把字段级回退回填到 ``ReloadReport.errors``。

        Returns:
            True 表示未发现任何问题；False 表示存在字段级回退。
        """
        ok = True

        def record(message: str) -> None:
            """同一条错误消息同时写入 logger 与 errors 列表。"""
            nonlocal ok
            ok = False
            logger.error(message)
            if errors is not None:
                errors.append(message)

        if not isinstance(raw, dict):
            record(f"配置顶层必须是对象（平台名 -> 配置），实际类型: {type(raw).__name__}")
            return False

        for platform, cfg in raw.items():
            if not isinstance(platform, str) or not platform.strip():
                record(f"配置中的平台名必须是非空字符串，实际值: {platform!r}")
                continue
            if not isinstance(cfg, dict):
                record(f"平台 {platform} 的配置必须是对象，实际类型: {type(cfg).__name__}")
                continue

            url = cfg.get("publish_url")
            if not isinstance(url, str) or not url.startswith("https://"):
                record(f"平台 {platform} 的 publish_url 缺失或不以 https:// 开头，已回退内置默认值")

            for name in SELECTOR_FIELDS:
                if name not in cfg:
                    continue
                value = cfg[name]
                if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                    record(f"平台 {platform} 的 {name} 必须是字符串数组，已回退内置默认值")

            for name in INT_FIELDS:
                if name not in cfg:
                    continue
                value = cfg[name]
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    record(f"平台 {platform} 的 {name} 必须是非负整数，已回退内置默认值")

            if "supports_multi_image" in cfg and not isinstance(cfg["supports_multi_image"], bool):
                record(f"平台 {platform} 的 supports_multi_image 必须是布尔值，已回退内置默认值")
            if "notes" in cfg and not isinstance(cfg["notes"], str):
                record(f"平台 {platform} 的 notes 必须是字符串，已回退内置默认值")

            if "schedule_time_format" in cfg and not isinstance(cfg["schedule_time_format"], str):
                record(f"平台 {platform} 的 schedule_time_format 必须是字符串，已回退内置默认值")

            if "schedule_mode" in cfg and cfg["schedule_mode"] not in SCHEDULE_MODES:
                record(
                    f"平台 {platform} 的 schedule_mode 必须是 {'/'.join(SCHEDULE_MODES)} 之一，"
                    f"实际值: {cfg['schedule_mode']!r}，已回退 auto"
                )

            if "schedule_steps" in cfg:
                steps = cfg["schedule_steps"]
                if not isinstance(steps, list):
                    record(f"平台 {platform} 的 schedule_steps 必须是数组，已回退内置默认值")
                else:
                    for index, step in enumerate(steps):
                        if not isinstance(step, dict):
                            record(f"平台 {platform} 的 schedule_steps[{index}] 必须是对象，已忽略该步骤")
                            continue
                        action = step.get("action")
                        if action not in SCHEDULE_ACTIONS:
                            record(
                                f"平台 {platform} 的 schedule_steps[{index}].action 必须是 "
                                f"{'/'.join(SCHEDULE_ACTIONS)} 之一，实际值: {action!r}，已忽略该步骤"
                            )
                            continue
                        if action in ("click", "scroll_click", "set") and not isinstance(step.get("selector"), str):
                            record(
                                f"平台 {platform} 的 schedule_steps[{index}] 缺少字符串型 selector，已忽略该步骤"
                            )
                        if action in ("js_click", "set", "cdp_click") and not isinstance(step.get("value"), str):
                            record(
                                f"平台 {platform} 的 schedule_steps[{index}] 缺少字符串型 value，已忽略该步骤"
                            )
                        if action == "wait" and not isinstance(step.get("ms"), int):
                            record(f"平台 {platform} 的 schedule_steps[{index}] 的 ms 必须是整数，已忽略该步骤")

            if "schedule_verify" in cfg:
                verify = cfg["schedule_verify"]
                if not isinstance(verify, dict):
                    record(f"平台 {platform} 的 schedule_verify 必须是对象，已回退内置默认值")
                else:
                    if not isinstance(verify.get("js"), str) or not str(verify.get("js")).strip():
                        record(
                            f"平台 {platform} 的 schedule_verify.js 必须是非空字符串（回读定时时间的脚本），"
                            "已忽略该平台的定时时间校验"
                        )
                    tolerance = verify.get("tolerance_minutes", 0)
                    if isinstance(tolerance, bool) or not isinstance(tolerance, int) or tolerance < 0:
                        record(f"平台 {platform} 的 schedule_verify.tolerance_minutes 必须是非负整数，已按 0 处理")

            if "login_indicators" in cfg:
                indicators = cfg["login_indicators"]
                if not isinstance(indicators, list):
                    record(f"平台 {platform} 的 login_indicators 必须是数组，已回退内置默认值")
                else:
                    for index, item in enumerate(indicators):
                        if not isinstance(item, dict):
                            record(f"平台 {platform} 的 login_indicators[{index}] 必须是对象，已忽略该规则")
                            continue
                        for key in ("selector", "url_contains", "text_contains"):
                            if key in item and not isinstance(item[key], str):
                                record(f"平台 {platform} 的 login_indicators[{index}].{key} 必须是字符串")
                        if "require_visible" in item and not isinstance(item["require_visible"], bool):
                            record(
                                f"平台 {platform} 的 login_indicators[{index}].require_visible 必须是布尔值"
                            )

        return ok

    def _build_adapter(self, name: str, cfg: dict[str, Any]) -> PlatformAdapter:
        """把单个平台的 JSON 配置转换成 PlatformAdapter，非法字段回退内置默认。"""
        builtin = BUILTIN_ADAPTERS.get(name)

        url = cfg.get("publish_url")
        if not (isinstance(url, str) and url.startswith("https://")):
            url = builtin.publish_url if builtin else _GENERIC_ADAPTER_TEMPLATE.publish_url

        def pick_list(key: str) -> list[str]:
            value = cfg.get(key)
            if isinstance(value, list) and all(isinstance(item, str) for item in value):
                return list(value)
            return list(getattr(builtin, key, [])) if builtin else []

        def pick_int(key: str) -> int:
            value = cfg.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
            return int(getattr(builtin, key, 0)) if builtin else 0

        supports = cfg.get("supports_multi_image")
        if not isinstance(supports, bool):
            supports = bool(getattr(builtin, "supports_multi_image", False)) if builtin else False

        notes = cfg.get("notes")
        if not isinstance(notes, str):
            notes = builtin.notes if builtin else ""

        raw_rules = cfg.get("login_indicators", [])
        if isinstance(raw_rules, list):
            rules = self._build_rules(name, raw_rules)
        else:
            rules = list(builtin.login_indicators) if builtin else []

        steps = self._build_schedule_steps(name, cfg.get("schedule_steps"))

        time_format = cfg.get("schedule_time_format")
        if not isinstance(time_format, str) or not time_format:
            time_format = getattr(builtin, "schedule_time_format", "%Y-%m-%d %H:%M") if builtin else "%Y-%m-%d %H:%M"

        schedule_mode = cfg.get("schedule_mode")
        if schedule_mode not in SCHEDULE_MODES:
            schedule_mode = getattr(builtin, "schedule_mode", "auto") if builtin else "auto"

        manual = cfg.get("requires_manual_confirm")
        if not isinstance(manual, bool):
            manual = bool(getattr(builtin, "requires_manual_confirm", False)) if builtin else False

        settle_ms = pick_int("upload_settle_ms")
        if settle_ms <= 0:
            settle_ms = int(getattr(builtin, "upload_settle_ms", 6000)) if builtin else 6000

        ready_selector = cfg.get("schedule_ready_selector")
        if not isinstance(ready_selector, str):
            ready_selector = getattr(builtin, "schedule_ready_selector", "") if builtin else ""

        ready_timeout = pick_int("schedule_ready_timeout_ms")
        if ready_timeout <= 0:
            ready_timeout = int(getattr(builtin, "schedule_ready_timeout_ms", 60000)) if builtin else 60000

        verify = self._build_schedule_verify(name, cfg.get("schedule_verify"), builtin)

        tz_name = cfg.get("schedule_timezone")
        if not isinstance(tz_name, str):
            tz_name = getattr(builtin, "schedule_timezone", "") if builtin else ""

        return PlatformAdapter(
            name=name,
            publish_url=url,
            token_source_url=(
                cfg.get("token_source_url")
                if isinstance(cfg.get("token_source_url"), str)
                else (getattr(builtin, "token_source_url", "") if builtin else "")
            ),
            login_indicators=rules,
            file_input_selectors=pick_list("file_input_selectors"),
            tab_switch_selectors=pick_list("tab_switch_selectors"),
            pre_upload_click_selectors=pick_list("pre_upload_click_selectors"),
            post_upload_click_selectors=pick_list("post_upload_click_selectors"),
            upload_settle_ms=settle_ms,
            requires_manual_confirm=manual,
            title_selectors=pick_list("title_selectors"),
            title_max_chars=pick_int("title_max_chars"),
            body_selectors=pick_list("body_selectors"),
            draft_btn_selectors=pick_list("draft_btn_selectors"),
            publish_btn_selectors=pick_list("publish_btn_selectors"),
            max_images=pick_int("max_images"),
            supports_multi_image=supports,
            page_ready_timeout_ms=pick_int("page_ready_timeout_ms"),
            schedule_steps=steps,
            schedule_ready_selector=ready_selector,
            schedule_ready_timeout_ms=ready_timeout,
            schedule_submit_selectors=pick_list("schedule_submit_selectors"),
            schedule_time_format=time_format,
            schedule_mode=schedule_mode,
            media_kinds=pick_list("media_kinds"),
            schedule_min_lead_minutes=pick_int("schedule_min_lead_minutes"),
            schedule_max_ahead_hours=pick_int("schedule_max_ahead_hours"),
            notes=notes,
            schedule_verify=verify,
            schedule_timezone=tz_name.strip(),
        )

    @staticmethod
    def _build_schedule_verify(
        platform: str, raw: Any, builtin: PlatformAdapter | None
    ) -> dict[str, Any]:
        """构造定时时间回读配置；非法或缺失时回退内置默认值（可能是空字典）。

        Args:
            platform: 平台名，仅用于日志。
            raw: JSON 里的 ``schedule_verify`` 原始值。
            builtin: 同平台的内置适配器，用于字段级兜底。

        Returns:
            ``{"js": str, "tolerance_minutes": int}``，没有回读脚本时返回 ``{}``。
        """
        fallback = dict(getattr(builtin, "schedule_verify", {}) or {}) if builtin else {}
        if not isinstance(raw, dict):
            if raw is not None:
                logger.error("平台 %s 的 schedule_verify 不是对象，已回退内置默认值", platform)
            return fallback

        script = raw.get("js")
        if not isinstance(script, str) or not script.strip():
            logger.error("平台 %s 的 schedule_verify.js 非法，已回退内置默认值", platform)
            return fallback

        tolerance = raw.get("tolerance_minutes", 0)
        if isinstance(tolerance, bool) or not isinstance(tolerance, int) or tolerance < 0:
            logger.error("平台 %s 的 schedule_verify.tolerance_minutes 非法，已按 0 处理", platform)
            tolerance = 0
        return {"js": script, "tolerance_minutes": tolerance}

    @staticmethod
    def _build_schedule_steps(platform: str, items: Any) -> list[dict[str, Any]]:
        """过滤非法定时步骤，保留字段齐备的合法步骤。"""
        if not isinstance(items, list):
            return []
        steps: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            if not isinstance(item, dict) or item.get("action") not in SCHEDULE_ACTIONS:
                logger.error("平台 %s 的 schedule_steps[%d] 非法，已忽略", platform, index)
                continue
            action = item["action"]
            if action in ("click", "scroll_click", "set", "picker_open") and not isinstance(item.get("selector"), str):
                logger.error("平台 %s 的 schedule_steps[%d] 缺少 selector，已忽略", platform, index)
                continue
            if action in ("js_click", "set", "cdp_click") and not isinstance(item.get("value"), str):
                logger.error("平台 %s 的 schedule_steps[%d] 缺少 value，已忽略", platform, index)
                continue
            if action == "wait" and not isinstance(item.get("ms"), int):
                logger.error("平台 %s 的 schedule_steps[%d] 缺少整数 ms，已忽略", platform, index)
                continue
            steps.append(dict(item))
        return steps

    @staticmethod
    def _build_rules(platform: str, items: list[Any]) -> list[SelectorRule]:
        """构造 SelectorRule 列表，丢弃全空规则与非法规则。"""
        rules: list[SelectorRule] = []
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                logger.error("平台 %s 的 login_indicators[%d] 不是对象，已忽略", platform, index)
                continue
            selector = item.get("selector", "")
            url_contains = item.get("url_contains", "")
            text_contains = item.get("text_contains", "")
            require_visible = item.get("require_visible", True)
            if not all(isinstance(x, str) for x in (selector, url_contains, text_contains)):
                logger.error("平台 %s 的 login_indicators[%d] 条件字段必须为字符串，已忽略", platform, index)
                continue
            if not isinstance(require_visible, bool):
                logger.warning("平台 %s 的 login_indicators[%d].require_visible 非法，按 True 处理", platform, index)
                require_visible = True
            if not (selector or url_contains or text_contains):
                logger.warning("平台 %s 的 login_indicators[%d] 条件全空，已忽略", platform, index)
                continue
            rules.append(
                SelectorRule(
                    selector=selector,
                    url_contains=url_contains,
                    text_contains=text_contains,
                    require_visible=require_visible,
                )
            )
        return rules


# ---------------------------------------------------------------------------
# 模块级默认加载器：供 platform_adapters.get_adapter 与旧调用方共享。
# ---------------------------------------------------------------------------
_default_loader: SelectorConfigLoader | None = None


def get_default_loader() -> SelectorConfigLoader:
    """返回进程级默认加载器（首次访问时创建）。"""
    global _default_loader
    if _default_loader is None:
        _default_loader = SelectorConfigLoader(default_config_path())
    return _default_loader


def get_adapter(platform: str) -> PlatformAdapter:
    """默认加载器的 get_adapter 代理。"""
    return get_default_loader().get_adapter(platform)


def get_all_adapters() -> dict[str, PlatformAdapter]:
    """默认加载器的 all_adapters 代理，供 PLATFORM_ADAPTERS 兼容别名使用。"""
    return get_default_loader().all_adapters()


def reload_selectors() -> ReloadReport:
    """默认加载器的 reload 代理。"""
    return get_default_loader().reload()
