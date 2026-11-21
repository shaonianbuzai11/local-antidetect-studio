"""本机定时调度器（Local Scheduler）。

用途：让「平台没有原生定时发布能力」的场景也能定时发布——例如未开通会员的
微博、TikTok / YouTube / Instagram / X 等海外平台。做法是把任务持久化到
``scheduled_jobs`` 表，由后台守护线程轮询，到点后调用分发引擎以 publish 模式执行。

设计约束：
1. 进程退出后任务不丢，重启 ``StudioApp`` 会自动拉起守护线程继续等待；
2. 引擎同一时刻只允许一批任务，忙时任务保持 pending 并按退避策略重试；
3. 调度线程内的任何异常都不得影响主服务，全部降级为日志 + 任务状态标记。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable

logger = logging.getLogger(__name__)

TIME_FMT = "%Y-%m-%d %H:%M:%S"

# 提交成功后视为「执行中」的时长，超过后自动归档为 done。
RUNNING_GRACE_MIN = 10


def local_now_text(moment: datetime | None = None) -> str:
    """返回本地时间文本（不带时区偏移，便于字符串比较排序）。"""
    return (moment or datetime.now()).strftime(TIME_FMT)


class LocalScheduler:
    """轮询 ``scheduled_jobs`` 并在到点时触发分发。"""

    def __init__(
        self,
        db: Any,
        fire: Callable[[dict[str, Any]], Any],
        poll_sec: int = 20,
    ) -> None:
        """
        Args:
            db: ``db.Database`` 实例。
            fire: 回调，收到一条任务字典后执行发布；抛 ``RuntimeError`` 视为
                「引擎忙，稍后重试」，其余异常视为任务失败。
            poll_sec: 轮询间隔秒数，最小 5。
        """
        self.db = db
        self._fire = fire
        self.poll_sec = max(5, int(poll_sec))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._retry_after: dict[int, float] = {}

    # -- 生命周期 ---------------------------------------------------------
    def start(self) -> bool:
        """启动守护线程；已在运行时不重复启动。"""
        if self._thread and self._thread.is_alive():
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="local-scheduler", daemon=True)
        self._thread.start()
        logger.info("本机定时调度器已启动，轮询间隔 %ss", self.poll_sec)
        return True

    def stop(self) -> None:
        self._stop.set()

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop.is_set())

    # -- 主循环 -----------------------------------------------------------
    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - 调度线程绝不退出
                logger.exception("定时调度轮询异常")
            self._stop.wait(self.poll_sec)

    def tick(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """执行一轮检查，返回本轮被触发的任务列表（便于测试）。"""
        current = now or datetime.now()
        self._archive_stale_running(current)

        fired: list[dict[str, Any]] = []
        for job in self.db.due_scheduled_jobs(local_now_text(current)):
            job_id = int(job["id"])
            if self._retry_after.get(job_id, 0) > current.timestamp():
                continue
            try:
                self._fire(job)
            except RuntimeError as exc:
                # 引擎正忙：保持 pending，60 秒后再试，不消耗 attempts。
                self._retry_after[job_id] = current.timestamp() + 60
                self.db.update_scheduled_job(job_id, last_error=f"引擎忙，60 秒后重试：{exc}")
                logger.warning("定时任务 %s 触发失败（引擎忙）：%s", job_id, exc)
                continue
            except Exception as exc:  # noqa: BLE001
                attempts = int(job.get("attempts") or 0) + 1
                self.db.update_scheduled_job(
                    job_id,
                    status="error",
                    attempts=attempts,
                    last_error=f"{type(exc).__name__}: {exc}",
                )
                logger.exception("定时任务 %s 触发异常", job_id)
                continue

            self.db.update_scheduled_job(
                job_id,
                status="running",
                attempts=int(job.get("attempts") or 0) + 1,
                last_error="已交给分发引擎执行",
            )
            self._retry_after.pop(job_id, None)
            fired.append(job)
            logger.info("定时任务 %s 已触发（%s / %s）", job_id, job.get("platform"), job.get("run_at"))
        return fired

    def _archive_stale_running(self, now: datetime) -> None:
        """把超时未回收结果的 running 任务标为 error，避免列表长期挂红。

        注意：这里**不能**标 done。原先标 done 会让「触发后发布失败」的任务
        在界面上看起来是成功的，收费场景下属于谎报。真正成功的结果由
        ``StudioApp._watch_scheduled_job`` 依据引擎终态回写。
        """
        cutoff = now - timedelta(minutes=RUNNING_GRACE_MIN)
        for job in self.db.list_scheduled_jobs(status="running", limit=100):
            try:
                submitted = datetime.strptime(str(job.get("updated_at") or ""), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            if submitted <= cutoff:
                self.db.update_scheduled_job(
                    int(job["id"]),
                    status="error",
                    last_error="已触发但 10 分钟内没回收到结果，请到分发状态面板核对",
                )

    # -- 供 UI 使用的视图 --------------------------------------------------
    def summary(self) -> dict[str, Any]:
        """返回待执行数量与最近任务，供前端展示。"""
        pending = self.db.list_scheduled_jobs(status="pending", limit=100)
        recent = self.db.list_scheduled_jobs(limit=50)
        return {
            "running": self.running,
            "pending_count": len(pending),
            "next_run_at": pending[0]["run_at"] if pending else "",
            "jobs": [_decorate(job) for job in recent],
        }


def _decorate(job: dict[str, Any]) -> dict[str, Any]:
    """把 media_json 还原成数组，并补一个人类可读状态。"""
    item = dict(job)
    try:
        item["media_paths"] = json.loads(item.pop("media_json", "[]") or "[]")
    except (ValueError, TypeError):
        item["media_paths"] = []
    return item
