"""发布前体检：在真正打开浏览器之前，把「这一单必失败」的原因全部列出来。

设计原则
--------
1. **纯函数、零副作用**：不启动浏览器、不改数据库，只读账号/代理/排期，
   因此可以在前端「开始分发」之前反复调用，也便于单元测试。
2. **blocker / warning 两级**：blocker 表示继续下去一定失败或做错事（必须处理），
   warning 表示会降级但不阻断（例如标题会被截断、平台会走本机定时）。
3. **与引擎同源**：定时路由复用 ``PublishTaskManager._schedule_route``，
   标题上限、素材类型、定时窗口全部读平台适配器，避免 UI 与引擎各说一套。
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from platform_adapters import PlatformAdapter
from selector_config import get_adapter as load_adapter

VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".avi", ".webm", ".flv", ".wmv"})
IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"})
AUDIO_EXTS = frozenset({".mp3", ".m4a", ".wav", ".aac", ".flac"})

_MODE_LABELS = {"draft": "存草稿", "publish": "直接发布", "schedule": "定时发布"}
_ROUTE_LABELS = {"native": "平台原生定时", "local": "本机定时队列", "none": "不做定时"}


def media_kind(path: str) -> str:
    """按后缀判断素材类型：video / image / audio / other。"""
    ext = Path(str(path)).suffix.lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in AUDIO_EXTS:
        return "audio"
    return "other"


@dataclass
class Issue:
    """一条体检结论。account_id=0 表示整单级别的问题。"""

    level: str  # blocker | warning | info
    code: str
    message: str
    account_id: int = 0
    platform: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PreflightResult:
    blockers: list[Issue] = field(default_factory=list)
    warnings: list[Issue] = field(default_factory=list)
    infos: list[Issue] = field(default_factory=list)
    accounts: list[dict[str, Any]] = field(default_factory=list)
    media: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.blockers

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "blockers": [i.to_dict() for i in self.blockers],
            "warnings": [i.to_dict() for i in self.warnings],
            "infos": [i.to_dict() for i in self.infos],
            "accounts": self.accounts,
            "media": self.media,
            "summary": {
                "blockers": len(self.blockers),
                "warnings": len(self.warnings),
                "accounts": len(self.accounts),
            },
        }


def parse_schedule_text(text: str) -> datetime | None:
    """解析 ``YYYY-MM-DD HH:MM[:SS]``（也接受 ISO 的 T 分隔）；非法返回 None。"""
    raw = (text or "").strip().replace("T", " ")
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def schedule_route(adapter: PlatformAdapter) -> str:
    """与引擎完全一致的定时路由判定（避免 UI 显示与实际行为不符）。"""
    mode = (getattr(adapter, "schedule_mode", "") or "auto").strip().lower()
    if mode in ("none", "native", "local"):
        return mode
    return "native" if adapter.schedule_steps else "local"


def _inspect_media(paths: list[str]) -> tuple[dict[str, Any], list[Issue]]:
    """统计素材类型与大小，缺失/非法路径记为 blocker。"""
    issues: list[Issue] = []
    kinds: dict[str, int] = {"video": 0, "image": 0, "audio": 0, "other": 0}
    total_mb = 0.0
    missing: list[str] = []
    for raw in paths:
        text = str(raw).strip()
        if not text:
            continue
        kind = media_kind(text)
        kinds[kind] = kinds.get(kind, 0) + 1
        try:
            stat = os.stat(text)
        except OSError:
            missing.append(text)
            continue
        total_mb += stat.st_size / (1024 * 1024)
    for path in missing:
        issues.append(Issue("blocker", "media_missing", f"素材不存在或无法访问：{path}"))
    if kinds["other"]:
        issues.append(Issue("blocker", "media_unknown_ext", f"有 {kinds['other']} 个素材后缀不被任何平台接受"))
    info = {
        "count": sum(kinds.values()),
        "kinds": kinds,
        "total_mb": round(total_mb, 2),
        "missing": missing,
    }
    if total_mb >= 200:
        issues.append(Issue(
            "warning", "media_large",
            f"素材合计 {total_mb:.0f}MB，上传+转码耗时较长；定时任务请留足时间，"
            "本机定时需要保持程序运行。",
        ))
    return info, issues


def _account_platform_issues(
    adapter: PlatformAdapter,
    kinds: dict[str, int],
    title: str,
    mode: str,
    when: datetime | None,
    now: datetime,
) -> list[Issue]:
    """单账号视角的素材/文案/定时窗口校验。"""
    out: list[Issue] = []
    platform = adapter.name
    kind_label = {"video": "视频", "image": "图片", "audio": "音频", "text": "纯文字"}

    # 1) 素材类型是否被平台接受
    allowed = [k for k in (adapter.media_kinds or []) if k]
    allowed_text = "/".join(kind_label.get(k, k) for k in allowed)
    if allowed:
        provided = [k for k in ("video", "image", "audio") if kinds.get(k)]
        if not provided:
            if "text" not in allowed:
                out.append(Issue(
                    "blocker", "media_required",
                    f"必须有素材（该平台只收 {allowed_text}），当前未选择任何素材",
                    platform=platform,
                ))
        else:
            rejected = [k for k in provided if k not in allowed]
            if rejected:
                out.append(Issue(
                    "blocker", "media_kind_unsupported",
                    f"不接受 {'/'.join(kind_label.get(k, k) for k in rejected)} 素材"
                    f"（该平台只收 {allowed_text}）",
                    platform=platform,
                ))
        if kinds.get("image", 0) > max(1, adapter.max_images):
            out.append(Issue(
                "warning", "images_truncated",
                f"单条最多 {adapter.max_images} 张图，本次 {kinds['image']} 张，超出部分会被丢弃",
                platform=platform,
            ))

    # 2) 标题长度（引擎会截断，但用户应知道）
    limit = int(getattr(adapter, "title_max_chars", 0) or 0)
    if limit and len(title) > limit:
        out.append(Issue(
            "warning", "title_too_long",
            f"标题硬限 {limit} 字，当前 {len(title)} 字，将自动截断为「{title[:limit]}」",
            platform=platform,
        ))

    # 3) 定时窗口（时间本身已过去时不再重复报窗口问题）
    if mode == "schedule" and when is not None and when > now:
        lead = int(getattr(adapter, "schedule_min_lead_minutes", 0) or 0)
        ahead = int(getattr(adapter, "schedule_max_ahead_hours", 0) or 0)
        if lead and when < now + timedelta(minutes=lead):
            out.append(Issue(
                "blocker", "schedule_too_soon",
                f"定时至少要提前 {lead} 分钟，所选时间只剩 "
                f"{int((when - now).total_seconds() // 60)} 分钟",
                platform=platform,
            ))
        if ahead and when > now + timedelta(hours=ahead):
            out.append(Issue(
                "blocker", "schedule_too_far",
                f"最多只接受 {ahead} 小时内的定时，所选时间超出该窗口",
                platform=platform,
            ))
    return out


def run_preflight(
    db: Any,
    account_ids: list[int],
    *,
    title: str = "",
    body: str = "",
    tags: str = "",
    media_paths: list[str] | None = None,
    mode: str = "draft",
    scheduled_at: str = "",
    require_proxy: bool = True,
    per_account_content: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> PreflightResult:
    """对一整批分发做体检，返回结构化结论。

    Args:
        db: ``Database`` 实例，只读使用（账号、代理、已有排期）。
        account_ids: 本次要分发的账号。
        now: 便于测试注入当前时间。
    """
    now = now or datetime.now()
    result = PreflightResult()
    paths = [str(p).strip() for p in (media_paths or []) if str(p).strip()]

    if mode not in _MODE_LABELS:
        result.blockers.append(Issue("blocker", "mode_invalid", f"不支持的发布模式：{mode}"))
        return result

    media_info, media_issues = _inspect_media(paths)
    result.media = media_info
    for issue in media_issues:
        (result.blockers if issue.level == "blocker" else result.warnings).append(issue)

    when: datetime | None = None
    if mode == "schedule":
        when = parse_schedule_text(scheduled_at)
        if when is None:
            result.blockers.append(Issue(
                "blocker", "schedule_missing",
                "定时发布必须给出生效时间，格式 YYYY-MM-DD HH:MM",
            ))
        elif when <= now:
            result.blockers.append(Issue(
                "blocker", "schedule_in_past",
                f"定时时间 {when.strftime('%Y-%m-%d %H:%M')} 已过去，请选择未来时间",
            ))

    if not account_ids:
        result.blockers.append(Issue("blocker", "no_account", "请至少选择一个分发账号"))

    overrides = per_account_content or {}
    proxy_missing: list[str] = []
    for aid in account_ids:
        account = db.get_account(aid)
        if not account:
            result.blockers.append(Issue(
                "blocker", "account_missing", f"账号 ID {aid} 不存在，可能已被删除", account_id=aid,
            ))
            continue

        platform = str(account.get("platform", ""))
        name = str(account.get("name", aid))
        adapter = load_adapter(platform)
        route = schedule_route(adapter)
        proxy = db.get_proxy(account["proxy_id"]) if account.get("proxy_id") else None

        acc_issues: list[Issue] = []
        if require_proxy and not proxy:
            proxy_missing.append(name)
            acc_issues.append(Issue(
                "warning", "proxy_missing",
                f"账号「{name}」未绑定固定 IP，本次会被跳过（不会发文）；"
                "需要发就先去账号管理绑定代理，或取消勾选「强制固定 IP」走本机直连",
                account_id=aid, platform=platform,
            ))

        override = overrides.get(str(aid)) or overrides.get(aid) or {}
        eff_title = str(override.get("title") or title or "")
        eff_body = str(override.get("body") or body or "")

        if not eff_title.strip():
            acc_issues.append(Issue(
                "warning", "title_empty",
                f"账号「{name}」没有标题，多数平台会用默认占位标题",
                account_id=aid, platform=platform,
            ))
        if not eff_body.strip():
            acc_issues.append(Issue(
                "warning", "body_empty",
                f"账号「{name}」正文为空，发文会只剩标题，推荐语与话题都补不上",
                account_id=aid, platform=platform,
            ))

        if route == "none" and mode == "schedule":
            # 平台明确不做定时时，引擎会跳过该账号而不是失败；这里降级为提醒，
            # 避免一单里混了微博就把整批拦死。
            acc_issues.append(Issue(
                "warning", "schedule_unsupported",
                f"{platform} 已配置为不做定时，本次会被跳过（改存草稿/直发才会执行）",
                account_id=aid, platform=platform,
            ))

        acc_issues.extend(_account_platform_issues(adapter, media_info["kinds"], eff_title, mode, when, now))

        # 重复排期守卫：同一账号 + 同一分钟已有待发任务，直接拦下，避免重复投稿
        if mode == "schedule" and when is not None:
            for job in db.list_scheduled_jobs(status="pending", limit=500):
                if int(job.get("account_id") or 0) != aid:
                    continue
                if str(job.get("run_at", ""))[:16] != when.strftime("%Y-%m-%d %H:%M"):
                    continue
                acc_issues.append(Issue(
                    "blocker", "schedule_duplicate",
                    f"账号「{name}」在该时间点已有本机定时任务 #{job.get('id')}"
                    f"（{str(job.get('title', ''))[:20]}），重复提交会发两条",
                    account_id=aid, platform=platform,
                ))
                break

        for issue in acc_issues:
            issue.account_id = issue.account_id or aid
            issue.platform = issue.platform or platform
            if issue.level == "blocker":
                result.blockers.append(issue)
            else:
                result.warnings.append(issue)

        result.accounts.append({
            "account_id": aid,
            "account_name": name,
            "platform": platform,
            "route": route,
            "route_label": _ROUTE_LABELS.get(route, route),
            "proxy_label": f"{proxy['name']} ({proxy.get('exit_ip') or proxy.get('host')})" if proxy else "未绑定",
            "media_kinds": list(adapter.media_kinds or []),
            "title_max_chars": int(getattr(adapter, "title_max_chars", 0) or 0),
            "max_images": int(adapter.max_images or 1),
            "requires_manual_confirm": bool(adapter.requires_manual_confirm),
            "issues": [i.to_dict() for i in acc_issues],
        })

    # 全部账号都缺代理时，「跳过」等于整批白跑，必须升级为阻断项
    if proxy_missing and len(proxy_missing) == len(result.accounts):
        result.blockers.append(Issue(
            "blocker", "proxy_all_missing",
            f"本次选中的 {len(proxy_missing)} 个账号都没有绑定固定 IP，"
            "开着「强制固定 IP」会整批跳过、一条也发不出去。请绑定代理或取消该勾选。",
        ))

    # 整单摘要级提示
    if mode == "schedule" and when is not None:
        native = [a for a in result.accounts if a["route"] == "native"]
        local = [a for a in result.accounts if a["route"] == "local"]
        if local:
            result.warnings.append(Issue(
                "warning", "route_local",
                f"{len(local)} 个账号没有可用原生定时，将排进本机定时队列："
                "需要本机保持开机、本程序保持运行，到点才会自动发布",
            ))
        if native:
            result.infos.append(Issue(
                "info", "route_native",
                f"{len(native)} 个账号会直接写进平台原生定时，关掉本工具也照发",
            ))
        manual = [a for a in result.accounts if a["requires_manual_confirm"]]
        if manual:
            result.warnings.append(Issue(
                "warning", "route_manual",
                f"{len(manual)} 个账号（{', '.join(a['platform'] for a in manual)}）"
                "最后一步需要人工确认，引擎会停在待确认状态",
            ))

    return result


def platform_capabilities() -> list[dict[str, Any]]:
    """供前端展示的平台能力矩阵：这个平台能发什么、定时走哪条路、标题多长会被截。"""
    from selector_config import get_all_adapters

    rows: list[dict[str, Any]] = []
    for name, adapter in get_all_adapters().items():
        route = schedule_route(adapter)
        rows.append({
            "platform": name,
            "route": route,
            "route_label": _ROUTE_LABELS.get(route, route),
            "native_schedule": route == "native",
            "media_kinds": list(adapter.media_kinds or []),
            "title_max_chars": int(getattr(adapter, "title_max_chars", 0) or 0),
            "max_images": int(adapter.max_images or 1),
            "requires_manual_confirm": bool(adapter.requires_manual_confirm),
            "schedule_min_lead_minutes": int(getattr(adapter, "schedule_min_lead_minutes", 0) or 0),
            "schedule_max_ahead_hours": int(getattr(adapter, "schedule_max_ahead_hours", 0) or 0),
            "notes": adapter.notes,
        })
    return rows
