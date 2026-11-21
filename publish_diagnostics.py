"""分发过程诊断设施：结构化日志、失败快照与异常上下文。

日志格式严格为 8 段（以 `` | `` 分隔）：
    YYYY-MM-DD HH:MM:SS | LEVEL | jobId | accountId | platform | step | event | <JSON detail>

``detail`` 的键一律使用 snake_case，并在写盘前做敏感信息脱敏。
"""

from __future__ import annotations

import json
import logging
import re
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any

MAX_HTML_BYTES = 200 * 1024
TRACEBACK_MAX_CHARS = 4000

_SENSITIVE_KEY_PARTS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "cookie",
    "password",
    "passwd",
    "token",
    "secret",
    "authorization",
)
_SENSITIVE_VALUE_PATTERN = re.compile(
    r"(?i)(api[_-]?key|cookie|password|passwd|token|secret|authorization)\s*[=:]\s*[^\s,;]+"
)
# Bearer 后的 JWT 可能是任意长串，必须先整体脱敏，再由通用规则处理 "Authorization:" 前缀。
_BEARER_TOKEN_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_FILENAME_SAFE_PATTERN = re.compile(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+")


def _is_within(path: Path, directory: Path) -> bool:
    """判断 path 是否位于 directory 内（两者均应为 resolve 后的绝对路径）。"""
    try:
        path.relative_to(directory)
    except ValueError:
        return False
    return True


class _AppendFileHandler(logging.Handler):
    """每次写日志都打开/关闭文件，避免 Windows 上文件句柄被长期占用。"""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path

    def emit(self, record: logging.LogRecord) -> None:
        try:
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(self.format(record) + "\n")
        except OSError:
            self.handleError(record)


class PublishDiagnostics:
    """把分发步骤、快照与异常写入 ``data/`` 下的本地诊断文件。"""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.log_path = self.data_dir / "publish_debug.log"
        self.shots_dir = self.data_dir / "debug_shots"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.shots_dir.mkdir(parents=True, exist_ok=True)

        # 每个实例使用独立 logger 名，避免多实例（如单元测试）重复挂载 handler。
        logger_name = f"studio.publish_diagnostics.{id(self):x}"
        self._logger = logging.getLogger(logger_name)
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = True
        for existing in list(self._logger.handlers):
            self._logger.removeHandler(existing)
        handler = _AppendFileHandler(self.log_path)
        handler.setFormatter(logging.Formatter("%(message)s"))
        self._logger.addHandler(handler)
        self._handler = handler

    def close(self) -> None:
        """释放 logger 上的 handler（日志句柄本身按次打开，无需额外关闭）。"""
        self._logger.removeHandler(self._handler)
        self._handler.close()

    # -- 公开接口 ---------------------------------------------------------
    def log_step(self, job: Any, step: str, event: str, detail: dict[str, Any]) -> None:
        """记录一个分发步骤事件。

        Args:
            job: job 字典或带属性的对象，至少提供 id/account_id/platform。
            step: 步骤名，例如 ``upload`` / ``fill`` / ``draft``。
            event: 事件名，例如 ``selector_hit`` / ``selector_miss``。
            detail: 结构化详情（会被脱敏后以 JSON 写入）。
        """
        self._emit(logging.INFO, "INFO", job, step, event, detail)

    def snapshot(self, page: Any, job: Any, step: str) -> str:
        """保存页面 PNG 与截断后的 HTML 快照，返回 PNG 路径字符串。

        page 为 None 或 mock 时不抛异常；mock 未提供真实截图时补建空文件，
        以便调用方与单元测试都能拿到可访问的工件路径。
        """
        def safe_part(value: str, fallback: str) -> str:
            """仅保留文件名安全字符，杜绝 ``/``、``\\``、``..`` 等路径片段。"""
            cleaned = _FILENAME_SAFE_PATTERN.sub("_", value).strip("_")[:60]
            return cleaned or fallback

        safe_step = safe_part(str(step), "step")
        job_id = safe_part(self._field(job, "id") or self._field(job, "job_id"), "0")
        account_id = safe_part(self._field(job, "account_id"), "0")
        prefix = f"{job_id}_{account_id}_{safe_step}"
        shots_root = self.shots_dir.resolve()
        png_path = (self.shots_dir / f"{prefix}.png").resolve()
        html_path = (self.shots_dir / f"{prefix}.html").resolve()
        if not _is_within(png_path, shots_root) or not _is_within(html_path, shots_root):
            self._emit(
                logging.ERROR,
                "ERROR",
                job,
                step,
                "snapshot_path_rejected",
                {"png": str(png_path), "expected_dir": str(shots_root)},
            )
            return ""

        try:
            if page is not None and hasattr(page, "screenshot"):
                page.screenshot(path=str(png_path))
        except Exception as exc:  # noqa: BLE001 - 诊断设施本身不能让分发中断
            self._emit(
                logging.WARNING,
                "WARNING",
                job,
                step,
                "snapshot_png_failed",
                {"error": str(exc)},
            )
        if not png_path.exists():
            try:
                png_path.touch()
            except OSError:
                pass

        try:
            if page is not None and hasattr(page, "content"):
                content = str(page.content() or "")
                encoded = content.encode("utf-8")
                if len(encoded) > MAX_HTML_BYTES:
                    content = encoded[:MAX_HTML_BYTES].decode("utf-8", errors="ignore")
                html_path.write_text(content, encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            self._emit(
                logging.WARNING,
                "WARNING",
                job,
                step,
                "snapshot_html_failed",
                {"error": str(exc)},
            )

        self._emit(
            logging.INFO,
            "INFO",
            job,
            step,
            "snapshot",
            {"png": str(png_path), "html": str(html_path)},
        )
        return str(png_path)

    def exception(self, job: Any, step: str, exc: Exception) -> str:
        """记录带步骤上下文的 traceback，返回写出的日志行。"""
        traceback_text = traceback.format_exc()
        if not traceback_text or traceback_text.strip() in {"NoneType: None", ""}:
            traceback_text = f"{type(exc).__name__}: {exc}"
        return self._emit(
            logging.ERROR,
            "ERROR",
            job,
            step,
            "exception",
            {
                "type": type(exc).__name__,
                "message": str(exc)[:500],
                "traceback": traceback_text[-TRACEBACK_MAX_CHARS:],
            },
        )

    def read_tail(self, lines: int) -> str:
        """读取日志尾部 N 行（以换行连接）；文件不存在或 N<=0 时返回空串。"""
        if lines <= 0:
            return ""
        try:
            content = self.log_path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return ""
        return "\n".join(content.splitlines()[-lines:])

    def read_account_steps(self, account_id: int, limit: int = 200) -> list[dict[str, str]]:
        """从诊断日志里筛出某个账号的步骤流水（新→旧），供前端展开查看。

        日志行格式固定为
        ``时间 | 级别 | job_id | account_id | platform | step | event | detail_json``，
        因此按第 4 段精确匹配账号，避免把别的账号的步骤混进来。
        """
        if limit <= 0:
            return []
        steps: list[dict[str, str]] = []
        for line in self.read_tail(4000).splitlines():
            parts = line.split(" | ")
            if len(parts) < 7:
                continue
            if parts[3].strip() != str(account_id):
                continue
            steps.append({
                "time": parts[0],
                "level": parts[1],
                "step": parts[5],
                "event": parts[6],
                "detail": parts[7] if len(parts) > 7 else "",
            })
        return steps[-limit:]

    # -- 内部实现 ---------------------------------------------------------
    @staticmethod
    def _field(job: Any, key: str) -> str:
        """兼容 dict 与对象两种 job 形态，并清洗分隔符/换行。"""
        if isinstance(job, dict):
            value = job.get(key, "")
        else:
            value = getattr(job, key, "")
        if value is None:
            value = ""
        return PublishDiagnostics._clean(str(value))

    @staticmethod
    def _clean(value: str) -> str:
        """确保单个字段不会破坏 `` | `` 分段或制造多行。"""
        return value.replace("|", "/").replace("\r", " ").replace("\n", " ").strip()

    @classmethod
    def _sanitize(cls, value: Any) -> Any:
        """递归脱敏：敏感键直接置为 <redacted>，文本中的敏感赋值也替换。"""
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for key, item in value.items():
                key_text = str(key)
                if any(part in key_text.lower().replace("-", "_") for part in _SENSITIVE_KEY_PARTS):
                    result[key_text] = "<redacted>"
                else:
                    result[key_text] = cls._sanitize(item)
            return result
        if isinstance(value, (list, tuple)):
            return [cls._sanitize(item) for item in value]
        if isinstance(value, str):
            text = _BEARER_TOKEN_PATTERN.sub("Bearer <redacted>", value)
            return _SENSITIVE_VALUE_PATTERN.sub(r"\1=<redacted>", text)
        return value

    def _emit(
        self,
        level: int,
        level_name: str,
        job: Any,
        step: str,
        event: str,
        detail: dict[str, Any] | None,
    ) -> str:
        """格式化并写出一条日志，返回该行文本。"""
        detail_json = json.dumps(
            self._sanitize(detail or {}),
            ensure_ascii=False,
            default=str,
            separators=(",", ":"),
        )
        # detail 内部可能含换行，转义后仍是单行；再清洗一次确保格式严格。
        detail_json = self._clean(detail_json)
        line = " | ".join(
            (
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                level_name,
                self._field(job, "id") or self._field(job, "job_id"),
                self._field(job, "account_id"),
                self._field(job, "platform"),
                self._clean(str(step)),
                self._clean(str(event)),
                detail_json,
            )
        )
        self._logger.log(level, line)
        return line
