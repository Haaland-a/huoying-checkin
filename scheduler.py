# -*- coding: utf-8 -*-
"""可恢复的错峰调度器（Asia/Shanghai）。

设计：
- 统一入口：定时任务只向 task_center 入队，不再自己开线程池，因此与任务中心、
  批量执行共用账号锁和并发上限，不会在同一账号上并行跑两份。
- 错峰：每账号在 [主时间, 主时间 + window_minutes] 内拥有确定性分桶时刻，
  叠加有上限的抖动；计划写入 SQLite，重启/重复 tick 不改变时刻。
- 幂等重试：主时间后每个配置重试点最多消耗一次；只补今日未成功且当前不在
  队列/执行中的账号。进程在错峰或重试期间重启，会从持久化计划补跑一次，
  已错过的多个重试点合并为一次补跑，不会连环轰炸。
- 可测试：tick(now=epoch_or_datetime) 为纯确定性入口，不依赖后台线程。
"""
import hashlib
import os
import sys
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# 本地 vendor 依赖（离线/受限环境）
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

import config_store
import db
import task_center

TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_TIME = "23:00"
DEFAULT_RETRIES = ("23:05", "23:20", "23:45")
TICK_SECONDS = 2.0

_sched = None
_tick_lock = threading.RLock()
_time_key = None
_ticker_stop = None
_ticker_thread = None
_last_error = ""


def _parse_hhmm(text):
    try:
        h, m = str(text).split(":")
        h, m = int(h), int(m)
    except Exception:
        raise ValueError("时间必须是 HH:MM")
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError("时间必须是 HH:MM")
    return h, m


def _schedule_cfg(cfg=None):
    """把调度配置收敛为不可变快照，供 tick 与 job 安装共用。"""
    cfg = cfg or config_store.load()
    s = (cfg or {}).get("schedule") or {}
    time_text = str(s.get("time") or DEFAULT_TIME)
    try:
        h, m = _parse_hhmm(time_text)
        time_text = "%02d:%02d" % (h, m)
    except ValueError:
        time_text = DEFAULT_TIME
    retry_set = set()
    for t in s.get("retries") or []:
        try:
            rh, rm = _parse_hhmm(t)
            retry_set.add("%02d:%02d" % (rh, rm))
        except ValueError:
            continue
    retries = tuple(sorted(retry_set)) if retry_set else DEFAULT_RETRIES
    jmin = max(0.0, float(s.get("jitter_min", 2)))
    jmax = max(jmin, float(s.get("jitter_max", 8)))
    window = max(0.0, min(1440.0, float(s.get("window_minutes", 30))))
    concurrency = max(1, min(20, int(s.get("concurrency", 3) or 3)))
    return {
        "enabled": bool(s.get("enabled", True)),
        "time": time_text,
        "retries": retries,
        "jitter_min": jmin,
        "jitter_max": jmax,
        "window_minutes": window,
        "concurrency": concurrency,
    }


def _timing_key(s):
    return (s["time"], s["retries"], s["window_minutes"], s["jitter_min"], s["jitter_max"])


def _epoch(now=None):
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=TZ)
        return now.timestamp()
    return float(now)


def _at(day, hhmm):
    h, m = _parse_hhmm(hhmm)
    return datetime(day.year, day.month, day.day, h, m, tzinfo=TZ).timestamp()


def _slot_time(run_date, account_id, rank, count, base, cfg):
    """确定性分桶：第 rank 个账号落在自己的等宽时间桶内，抖动不跨桶、不越窗口。"""
    window_sec = cfg["window_minutes"] * 60.0
    if count <= 0 or window_sec <= 0:
        return base
    bucket = window_sec / count
    seed = ("%s:%s" % (run_date, account_id)).encode("ascii")
    frac = int.from_bytes(hashlib.sha256(seed).digest()[:8], "big") / float(1 << 64)
    jitter = cfg["jitter_min"] + frac * (cfg["jitter_max"] - cfg["jitter_min"])
    offset = min(window_sec, bucket * rank + min(jitter, bucket))
    return base + offset


def _retry_offsets(cfg):
    """重试点相对“主时间”的偏移（秒），而不是相对每个账号的错峰时刻。

    因此主时间之后的重试点对窗口尾部的账号也有效；重试钟点早于主时间时
    自然落到次日（例如主 23:50、重试 00:05 → +15 分钟）。
    """
    bh, bm = _parse_hhmm(cfg["time"])
    base_sec = bh * 3600 + bm * 60
    offsets = set()
    for text in cfg["retries"]:
        rh, rm = _parse_hhmm(text)
        delta = (rh * 3600 + rm * 60) - base_sec
        if delta < 0:
            delta += 86400
        if delta > 0:
            offsets.add(delta)
    return sorted(offsets)


def _retry_deadlines(planned_at, cfg):
    return [float(planned_at) + float(d) for d in _retry_offsets(cfg)]


def _allowed_attempts(planned_at, cfg, nowt):
    """首次执行 1 次 + 该账号计划时刻之后已经到期的重试次数。"""
    return 1 + sum(1 for r in _retry_deadlines(planned_at, cfg) if r <= nowt)


def _day_horizon(day, cfg):
    """某调度日最后一个有效机会：窗口末端再叠加重试偏移。"""
    base = _at(day, cfg["time"])
    offsets = _retry_offsets(cfg)
    return base + cfg["window_minutes"] * 60.0 + (max(offsets) if offsets else 0.0)


def _candidate_days(today, cfg, nowt):
    """今天 + 必要时昨天：跨午夜的重试与错峰尾部仍归昨天的计划。"""
    days = [today]
    yesterday = today - timedelta(days=1)
    if nowt <= _day_horizon(yesterday, cfg):
        days.insert(0, yesterday)
    return days


def tick(now=None):
    """按持久化计划派发到期账号；可重复调用、可注入时间做确定性测试。"""
    nowt = _epoch(now)
    local = datetime.fromtimestamp(nowt, TZ)
    run_date = local.strftime("%Y-%m-%d")
    result = {"run_date": run_date, "enabled": False, "dispatched": [],
              "skipped_busy": [], "done": 0, "waiting": 0}
    with _tick_lock:
        # 在锁内读取配置，避免 apply_config 刚删旧计划又被旧配置 tick 重建。
        cfg = _schedule_cfg()
        result["enabled"] = cfg["enabled"]
        if not cfg["enabled"]:
            return result
        # 每 tick 重新读取账号：新建、停用、启用均即时反映，无需重启进程。
        accounts = [a for a in db.list_accounts() if a.get("enabled")]
        if not accounts:
            return result
        count = len(accounts)
        for day in _candidate_days(local.date(), cfg, nowt):
            day_text = day.strftime("%Y-%m-%d")
            base = _at(day, cfg["time"])
            plans = {}
            for rank, acc in enumerate(accounts):
                aid = int(acc["id"])
                plan = db.get_schedule_plan(day_text, aid)
                if not plan:
                    # 首次见到该账号（当天新建/启用或刚启动）：计划时刻持久保存。
                    planned = _slot_time(day_text, aid, rank, count, base, cfg)
                    plan = db.ensure_schedule_plan(day_text, aid, planned)
                plans[aid] = plan
            status_map = db.today_status_map(day_text)
            for acc in accounts:
                aid = int(acc["id"])
                plan = plans[aid]
                st = status_map.get(aid) or {}
                if st.get("status") == "success":
                    if plan.get("status") != "done":
                        db.update_schedule_plan(day_text, aid, status="done")
                    result["done"] += 1
                    continue
                planned = float(plan["planned_at"])
                if planned > nowt:
                    result["waiting"] += 1
                    continue
                allowed = _allowed_attempts(planned, cfg, nowt)
                # budget_used = 已预约额度；attempts = 真正开始的次数（含租约恢复）。
                if int(plan.get("budget_used") or 0) >= allowed:
                    continue
                if task_center.is_account_busy(aid):
                    # 任务中心/手动执行占用账号：不耗额度，下个 tick 再看。
                    result["skipped_busy"].append(aid)
                    continue
                enq = task_center.enqueue_scheduled(day_text, aid, allowed, planned,
                                                     note="定时任务 %s" % day_text, now=nowt)
                enqueued = enq.get("enqueued") or []
                if not enqueued:
                    result["skipped_busy"].append(aid)
                    continue
                job_id = enqueued[0]["job_id"]
                # 停机跨过多个重试点合并为一次补跑：额度在入队事务内已推到 allowed。
                result["dispatched"].append({"account_id": aid, "job_id": job_id,
                                             "attempts": allowed, "run_date": day_text})
        return result


def run_daily(now=None):
    """主时间（及持久化补跑）入口：派发到期计划，不直接跑网络。"""
    return tick(now)


def run_retry(now=None):
    """重试入口：与主入口共用同一幂等计划，只补未成功且已到重试点的账号。"""
    return tick(now)


def run_manual_all(note="手动立即执行"):
    """界面「立即执行」：启用账号立即进入统一队列，仍由队列去重并遵守账号锁。"""
    ids = [a["id"] for a in db.list_accounts(enabled=True)]
    if not ids:
        return {"queued": [], "enqueued": [], "skipped": []}
    db.add_log(None, "", "调度", "info", "手动全量执行，账号数=%d" % len(ids))
    return task_center.enqueue(ids, note=note)


def _install_jobs(cfg):
    """重建 APScheduler 的展示/唤醒点；真正派发由持久化 tick 完成。"""
    if not _sched:
        return
    for job in list(_sched.get_jobs()):
        try:
            _sched.remove_job(job.id)
        except Exception:
            pass
    s = _schedule_cfg(cfg)
    if not s["enabled"]:
        return
    h, m = _parse_hhmm(s["time"])
    _sched.add_job(run_daily, CronTrigger(hour=h, minute=m, timezone=TZ),
                   id="daily", misfire_grace_time=3600, coalesce=True, max_instances=1)
    for i, text in enumerate(s["retries"]):
        rh, rm = _parse_hhmm(text)
        _sched.add_job(run_retry, CronTrigger(hour=rh, minute=rm, timezone=TZ),
                       id="retry_%d" % i, misfire_grace_time=3600, coalesce=True, max_instances=1)


def apply_config(cfg=None):
    """配置热生效；时间/窗口/抖动变化时仅丢弃今日尚未派发的旧计划。"""
    global _time_key
    with _tick_lock:
        cfg = cfg or config_store.load()
        s = _schedule_cfg(cfg)
        key = _timing_key(s)
        if _time_key is not None and key != _time_key:
            nowt = time.time()
            today = datetime.fromtimestamp(nowt, TZ)
            for day in _candidate_days(today.date(), s, nowt):
                db.delete_undispatched_schedule_plans(day.strftime("%Y-%m-%d"))
        _time_key = key
        _install_jobs(cfg)


def _tick_loop(stop_event):
    global _last_error
    while not stop_event.is_set():
        try:
            tick()
            _last_error = ""
        except Exception as e:
            msg = type(e).__name__
            if msg != _last_error:
                _last_error = msg
                try:
                    db.add_log(None, "", "调度", "fail", "调度 tick 异常: %s" % msg)
                except Exception:
                    pass
        if stop_event.wait(TICK_SECONDS):
            break


def start_scheduler():
    global _sched, _time_key, _ticker_stop, _ticker_thread
    if _sched:
        return _sched
    _sched = BackgroundScheduler(timezone=TZ)
    _sched.start()
    cfg = config_store.load()
    s = _schedule_cfg(cfg)
    # 配置可能在进程停机期间被修改。未派发计划按当前配置重新生成（确定性分桶，
    # 配置未变时 planned_at 不变）；已预约/有活跃作业的计划绝不删除。
    with _tick_lock:
        nowt = time.time()
        today = datetime.fromtimestamp(nowt, TZ)
        for day in _candidate_days(today.date(), s, nowt):
            db.delete_undispatched_schedule_plans(day.strftime("%Y-%m-%d"))
        _time_key = _timing_key(s)
    _install_jobs(cfg)
    task_center.ensure_workers()
    _ticker_stop = threading.Event()
    _ticker_thread = threading.Thread(target=_tick_loop, args=(_ticker_stop,),
                                      name="schedule-ticker", daemon=True)
    _ticker_thread.start()
    return _sched


def shutdown_scheduler():
    global _sched, _ticker_thread, _ticker_stop
    stop = _ticker_stop
    if stop is not None:
        stop.set()
    t = _ticker_thread
    if t and t.is_alive() and t is not threading.current_thread():
        t.join(timeout=3)
    if _sched:
        _sched.shutdown(wait=False)
    _sched = None
    _ticker_thread = None
    _ticker_stop = None


def next_run_times():
    """返回 APScheduler 主/重试点的下次触发时间，供前端倒计时/展示。"""
    if not _sched:
        return []
    out = []
    for job in _sched.get_jobs():
        out.append({"id": job.id, "next_run": str(job.next_run_time)})
    return out
