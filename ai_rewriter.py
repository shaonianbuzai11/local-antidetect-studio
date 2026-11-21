"""AI content rewriter (OpenAI-compatible) & local content folder scanner."""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from typing import Any

MEDIA_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".jpg", ".jpeg", ".png", ".webp", ".mp3", ".m4a", ".wav"}
TEXT_EXTS = {".txt", ".md"}

PLATFORM_STYLE_GUIDES: dict[str, str] = {
    "TikTok": "短视频平台。使用地道、口语化、有悬念钩子的英文（或目标地区语言）短标题与描述，配合3-5个高热度英文Hashtag。",
    "YouTube": "长短视频平台。标题需具备强点击率与搜索关键词（SEO），描述结构清晰并附带引导订阅话术与标签。",
    "Instagram": "视觉社交平台。文案简洁有质感，带生活化/审美感表达，结尾附5-8个精准英文Hashtag。",
    "X (Twitter)": "观点信息流平台。控制在240字符以内，开门见山抛出核心观点或金句，带1-2个话题标签。",
    "抖音": "国内短视频平台。标题前10个字必须有强情绪钩子或痛点，正文简短有互动引导，带3-5个热门中文标签。",
    "小红书": "种草社区。标题用爆款情绪/干货数字体（带适当Emoji），正文分段清晰、真实口吻、结尾引导收藏点赞，带5个左右标签。",
    "Bilibili": "中长视频社区。标题信息密度高、偏干货或有趣梗，简介补充背景信息与看点。",
    "视频号": "微信生态视频号。语气稳重接地气、适合熟人转发分享，标题通俗易懂，正文引导点赞推荐。",
    "公众号": "深度图文平台。标题有吸引力但不低俗，正文输出结构化导语与深度摘要。",
    "知乎": "问答知识社区。理性客观、逻辑严密，标题偏问题导向或深度解析。",
    "微博": "热点广场。简短犀利，使用 #双井号话题# 格式，适合快速传播。",
    "小宇宙": "播客平台。生成清晰的播客单集标题与 Shownotes（本期看点/时间轴占位/收听引导）。",
    "喜马拉雅": "音频平台。标题突出听觉价值与专辑系列感，简介适合音频听众阅读。",
    "知识星球": "付费社群。语气真诚像圈内干货复盘，直接给结论、方法论与实操要点。",
}


def scan_content_folder(folder_path: str) -> dict[str, Any]:
    """Scan a local directory for media files and text/markdown scripts."""
    root = Path(folder_path.strip())
    if not folder_path.strip() or not root.is_dir():
        raise FileNotFoundError(f"文件夹不存在: {folder_path}")

    media_files: list[dict[str, Any]] = []
    text_files: list[dict[str, Any]] = []

    for item in sorted(root.iterdir()):
        if not item.is_file():
            continue
        ext = item.suffix.lower()
        size_mb = round(item.stat().st_size / (1024 * 1024), 2)
        if ext in MEDIA_EXTS:
            media_files.append({
                "name": item.name,
                "path": str(item.resolve()),
                "ext": ext,
                "size_mb": size_mb,
            })
        elif ext in TEXT_EXTS:
            preview = ""
            try:
                preview = item.read_text(encoding="utf-8", errors="replace")[:4000]
            except Exception:
                pass
            text_files.append({
                "name": item.name,
                "path": str(item.resolve()),
                "ext": ext,
                "preview": preview,
            })

    return {"folder": str(root.resolve()), "media_files": media_files, "text_files": text_files}


def build_platform_prompt(account: dict[str, Any], source_title: str, source_text: str) -> str:
    platform = account.get("platform", "TikTok")
    region = account.get("region", "US")
    guide = PLATFORM_STYLE_GUIDES.get(platform, "根据该平台常见用户习惯进行本地化改写。")
    lang_hint = "简体中文" if region == "CN" or platform in {"抖音", "小红书", "Bilibili", "视频号", "公众号", "知乎", "微博", "小宇宙", "喜马拉雅", "知识星球"} else "English (or target local language)"

    return (
        f"你是一名资深跨平台内容运营专家。请将下面的原始素材改写为适合【{platform}】（目标地区：{region}，语言：{lang_hint}）的发布内容。\n"
        f"平台风格要求：{guide}\n\n"
        f"原始标题：{source_title or '（无）'}\n"
        f"原始文案/脚本：\n{source_text or '（无，请根据标题自由发挥）'}\n\n"
        "请严格只返回合法的 JSON 对象，不要包含 markdown 代码块标记，格式如下：\n"
        '{"title": "平台专属标题", "body": "平台专属正文/描述", "tags": "#标签1 #标签2 #标签3"}'
    )



def _strip_json_fences(content: str) -> dict[str, str]:
    content = content.strip()
    if content.startswith("```"):
        lines = content.splitlines()
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        content = "\n".join(lines).strip()
    parsed = json.loads(content)
    return {
        "title": str(parsed.get("title", "")),
        "body": str(parsed.get("body", "")),
        "tags": str(parsed.get("tags", "")),
    }


def call_gemini_native(api_key: str, model: str, prompt: str, timeout: float = 45.0) -> dict[str, str]:
    """Call native Gemini/Vertex generateContent using x-goog-api-key (supports both AIza and AQ. keys)."""
    clean_model = model.strip() or "gemini-2.5-flash"
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.7, "responseMimeType": "application/json"},
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    urls = [
        f"https://generativelanguage.googleapis.com/v1beta/models/{clean_model}:generateContent",
        f"https://aiplatform.googleapis.com/v1beta1/publishers/google/models/{clean_model}:generateContent",
    ]
    last_err: Exception | None = None
    for url in urls:
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key.strip()},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            text = raw["candidates"][0]["content"]["parts"][0]["text"]
            return _strip_json_fences(text)
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Gemini 原生接口调用失败: {last_err}")

def call_openai_compatible(
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    timeout: float = 45.0,
) -> dict[str, str]:
    """Call any OpenAI-compatible /chat/completions endpoint using stdlib urllib."""
    endpoint = base_url.rstrip("/")
    if not endpoint.endswith("/chat/completions"):
        endpoint = f"{endpoint}/chat/completions"

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "You output only valid JSON with keys: title, body, tags."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.7,
    }
    headers = {"Content-Type": "application/json"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = json.loads(resp.read().decode("utf-8"))

    content = raw["choices"][0]["message"]["content"].strip()
    if content.startswith("```"):
        lines = content.splitlines()
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        content = "\n".join(lines).strip()

    parsed = json.loads(content)
    return {
        "title": str(parsed.get("title", "")),
        "body": str(parsed.get("body", "")),
        "tags": str(parsed.get("tags", "")),
    }


def generate_per_account_content(
    accounts: list[dict[str, Any]],
    source_title: str,
    source_text: str,
    base_url: str,
    api_key: str,
    model: str,
) -> dict[int, dict[str, str]]:
    """Generate tailored title, body, and tags for each target account."""
    use_native_gemini = api_key.strip().startswith("AQ.") or (
        "generativelanguage.googleapis.com" in base_url and not base_url.rstrip("/").endswith("/openai")
    )
    if not use_native_gemini and (not base_url.strip() or not model.strip()):
        raise ValueError("请先在「系统设置」中填写 AI 模型的 API Base URL 和模型名称。")

    results: dict[int, dict[str, str]] = {}
    for acc in accounts:
        prompt = build_platform_prompt(acc, source_title, source_text)
        if use_native_gemini:
            results[int(acc["id"])] = call_gemini_native(api_key, model, prompt)
        else:
            results[int(acc["id"])] = call_openai_compatible(base_url, api_key, model, prompt)
    return results
