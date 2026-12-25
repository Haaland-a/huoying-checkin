# -*- coding: utf-8 -*-
"""任务中心：全账号扫描 + 执行队列。

- 扫描：逐个账号拉「今日签到状态 + 任务列表 + 活跃度 + 福利包」，结果缓存 5 分钟，
  后台线程执行、前端轮询进度；纯读接口，不会领取任何东西。
- 队列：账号内串行（每账号一把可重入锁，调度器也复用它）、账号间并发 1~3（取配置），
  支持单条重试与取消。执行复用 runner.run_account，逻辑与定时任务完全一致。
"""
import threading
import time
import traceback
import uuid

import checkin
import config_store
import db
import runner
import proxy_pool

TASK_NAMES = {
    "sign": "每日签到",
    "readArticle": "阅读文章",
    "like": "点赞",
    "dynamicArticle": "动态/村口",
    "scrollRecord": "浏览记录",
    "actCalendar": "活动日历",
    "wallpaper": "壁纸",
    "ninja": "忍者",
    "guestInfo": "访客信息",
    "goldHelper": "金币助手",
    "duel": "决斗场",
    "active": "游戏内活跃",
    "phone": "手机绑定",
}

_locks = {}
_locks_guard = threading.Lock()


def lock_for(account_id):
    """账号级锁：任务中心与调度器共用，避免同一账号被并发跑两次。"""
    with _locks_guard:
        lk = _locks.get(account_id)
        if lk is None:
            lk = threading.RLock()
            _locks[account_id] = lk
        return lk


# ---------------- 扫描 ----------------
_scan_lock = threading.Lock()
_scan_state = {"running": False, "at": None, "progress": "", "done": 0, "total": 0,
               "accounts": {}}


def scan_state():
    with _scan_lock:
        return {
            "running": _scan_state["running"],
            "at": _scan_state["at"],
            "progress": _scan_state["progress"],
            "done": _scan_state["done"],
            "total": _scan_state["total"],
            "accounts": list(_scan_state["accounts"].values()),
        }


def _scan_one(acc):
    out = {"account_id": acc["id"], "remark": acc.get("remark"), "role": acc.get("roleName"),
           "enabled": bool(acc.get("enabled")), "login_invalid": bool(acc.get("login_invalid")),
           "ok": False, "error": "", "signed": None, "integral": None,
           "tasks": [], "welfare": [], "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    if not acc.get("enabled"):
        out["error"] = "账号已停用"
        return out
    cred = db.get_account_credential(acc["id"])
    if not cred:
        out["error"] = "无可用凭证"
        return out
    try:
        with proxy_pool.lease(acc["id"]):
            return _scan_with_lease(acc, cred, out)
    except proxy_pool.ProxyError as e:
        out["error"] = "代理不可用：%s" % type(e).__name__
    except Exception as e:
        out["error"] = proxy_pool.safe_exc(e)
    return out


def _scan_with_lease(acc, cred, out):
    try:
        c = checkin.HyrzClient(cred, account_id=acc["id"])
        st, raw, _ = c.ams_checkin_status()
        if checkin.is_login_expired(raw):
            out["error"] = "登录态失效"
            out["login_invalid"] = True
            return out
        jd = (raw.get("modRet") or {}).get("jData") or {}
        out["signed"] = bool(jd.get("openid_jf_everyDay"))
        act = c.today_act_info()
        jd2 = act.get("jData") or {}
        out["integral"] = jd2.get("actIntegral")
        for t in (jd2.get("integralTaskList") or []):
            idx = t.get("index")
            out["tasks"].append({
                "index": idx,
                "name": TASK_NAMES.get(idx, idx),
                "curDone": t.get("curDone"),
                "leftQual": t.get("leftQual"),
                "auto": idx in checkin.AUTO_TASKS,
                "enabled": bool((config_store.get("modules", "task_types", default={}) or {}).get(idx, True)),
            })
        w = c.welfare_status()
        for it in (w.get("jData") or []) if isinstance(w.get("jData"), list) else ((w.get("jData") or {}).get("list") or []):
            out["welfare"].append({
                "index": it.get("index"), "name": it.get("name") or it.get("sName"),
                "leftQual": it.get("leftQual"), "curDone": it.get("curDone"),
                "jumpUrl": it.get("jumpUrl") or ((it.get("otherInfo") or {}).get("jumpUrl")),
            })
        out["ok"] = True
    except Exception as e:
        out["error"] = proxy_pool.safe_exc(e)
    return out


def start_scan():
    with _scan_lock:
        if _scan_state["running"]:
            return {"started": False, "reason": "扫描进行中"}
        _scan_state.update({"running": True, "progress": "准备中", "done": 0, "total": 0,
                            "accounts": {}})
    threading.Thread(target=_scan_worker, daemon=True).start()
    return {"started": True}


def _scan_one_serial(acc):
    # 扫描同样按账号串行；与队列/调度共用可重入锁，network 租约在内部取得。
    with lock_for(acc["id"]):
        return _scan_one(acc)


def _scan_worker():
    try:
        accounts = [a for a in db.list_accounts() if a.get("enabled")]
        with _scan_lock:
            _scan_state["total"] = len(accounts)
        for i, acc in enumerate(accounts, 1):
            with _scan_lock:
                _scan_state["progress"] = "扫描 %s" % (acc.get("remark") or acc["id"])
            res = _scan_one_serial(acc)
            with _scan_lock:
                _scan_state["accounts"][acc["id"]] = res
                _scan_state["done"] = i
            time.sleep(0.4)
        with _scan_lock:
            _scan_state["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _scan_state["progress"] = "完成"
    except Exception:
        with _scan_lock:
            _scan_state["progress"] = "扫描失败：" + traceback.format_exc(limit=1)[:150]
    finally:
        with _scan_lock:
            _scan_state["running"] = False


# ---------------- 执行队列 ----------------
_q_lock = threading.Lock()
_worker_count = 0
_inprocess_running = set()
_kick_cond = threading.Condition()
JOB_LEASE_SECONDS = 30.0
WORKER_LIMIT = 20
WORKER_POLL_SECONDS = 0.5


def _kick():
    with _kick_cond:
        _kick_cond.notify_all()


def ensure_workers():
    """幂等启动常驻 worker。重启后需再次调用以恢复持久队列。"""
    global _worker_count
    with _q_lock:
        if _worker_count >= WORKER_LIMIT:
            return
        start = _worker_count
        _worker_count = WORKER_LIMIT
    for i in range(start, WORKER_LIMIT):
        threading.Thread(target=_worker, name="task-worker-%d" % i, daemon=True).start()


_ensure_workers = ensure_workers


def enqueue(account_ids, note="", run_after=None):
    """把账号加入持久执行队列；同一账号已有未终态作业则不重复入队。"""
    accs = {a["id"]: a for a in db.list_accounts()}
    queued, enqueued, skipped = [], [], []
    for aid in account_ids:
        try:
            aid = int(aid)
        except (TypeError, ValueError):
            skipped.append({"account_id": aid, "reason": "账号不存在"})
            continue
        acc = accs.get(aid)
        if not acc:
            skipped.append({"account_id": aid, "reason": "账号不存在"})
            continue
        when = run_after.get(aid, run_after.get(str(aid))) if isinstance(run_after, dict) else run_after
        try:
            when = float(when) if when is not None else time.time()
        except (TypeError, ValueError):
            when = time.time()
        nowt = time.time()
        job, why = db.create_task_job(
            aid, acc.get("remark") or "", acc.get("roleName") or "", note or "排队中",
            not_before=max(nowt, when), now=nowt)
        if not job:
            skipped.append({"account_id": aid, "reason": "已在队列中" if why == "busy" else (why or "入队失败")})
            continue
        queued.append(job["id"])
        enqueued.append({"account_id": job["account_id"], "job_id": job["id"]})
    ensure_workers()
    _kick()
    return {"queued": queued, "enqueued": enqueued, "skipped": skipped}


def enqueue_scheduled(run_date, account_id, allowed, planned_at, note="", now=None):
    """调度器专用：额度预约与作业创建同一事务，避免重复 tick 多派发。

    ``now`` 由 tick 注入时沿用同一时钟，避免可注入时间的调度测试与真实
    系统时间混用；生产环境不传时仍取当前时间。
    """
    nowt = float(now) if now is not None else time.time()
    job, why = db.enqueue_scheduled_job(
        run_date, int(account_id), int(allowed), planned_at,
        note=note or ("定时签到 %s" % run_date), now=nowt)
    if job:
        ensure_workers()
        _kick()
        return {"queued": [job["id"]], "enqueued": [
            {"account_id": job["account_id"], "job_id": job["id"]}], "skipped": []}
    return {"queued": [], "enqueued": [], "skipped": [{"account_id": account_id, "reason": why}]}


def is_account_busy(account_id):
    """该账号是否已有排队/执行中的任务（跨重启持久）。"""
    aid = int(account_id)
    conn = db.get_conn()
    try:
        return bool(db.task_account_busy(conn, aid))
    finally:
        conn.close()


def _heartbeat_loop(job_id, owner, stop):
    interval = max(0.05, JOB_LEASE_SECONDS / 3.0)
    while not stop.wait(interval):
        try:
            if not db.renew_task_job_lease(job_id, owner, JOB_LEASE_SECONDS):
                return
        except Exception:
            # 暂时锁冲突时继续尝试续租；租约仍由数据库到期时间兜底。
            continue


def _worker():
    owner = "worker:%s" % uuid.uuid4().hex
    while True:
        job = None
        try:
            wanted = max(1, min(WORKER_LIMIT, int(config_store.get("schedule", "concurrency", default=2))))
            with _q_lock:
                exclude = tuple(_inprocess_running)
            job = db.claim_next_task_job(
                owner, now=time.time(), lease_seconds=JOB_LEASE_SECONDS,
                max_running=wanted, exclude_ids=exclude)
        except Exception:
            traceback.print_exc()
        if not job:
            with _kick_cond:
                _kick_cond.wait(timeout=WORKER_POLL_SECONDS)
            continue
        job_id = job["id"]
        with _q_lock:
            _inprocess_running.add(job_id)
        stop = threading.Event()
        hb = threading.Thread(target=_heartbeat_loop, args=(job_id, owner, stop),
                              name="task-heartbeat", daemon=True)
        hb.start()
        try:
            _run_job(job, owner)
        finally:
            stop.set()
            hb.join(timeout=1.0)
            with _q_lock:
                _inprocess_running.discard(job_id)
            _kick()


def _run_job(job, owner):
    job_id = job["id"]
    aid = job["account_id"]
    state, msg = "fail", ""
    try:
        with lock_for(aid):
            # 进程暂停后租约可能已被回收；执行前再次确认归属，旧持有者不能重放业务。
            if not db.task_job_owned(job_id, owner):
                return
            status = runner.run_account(aid, run_date=job.get("run_date") or None)
        state = "success" if status == "success" else (
            "skipped" if status == "skip" else (
            "login_invalid" if status == "login_invalid" else "fail")
            )
        msg = {"success": "执行成功", "skipped": "已跳过（停用或无凭证）",
               "login_invalid": "登录态失效", "fail": "执行失败"}.get(state, str(status))
    except Exception as e:
        state, msg = "fail", str(e)[:200]
        try:
            db.add_log(aid, job.get("remark"), "任务中心", "fail", "队列执行异常：%s" % str(e)[:200])
        except Exception:
            pass
    finally:
        try:
            db.finish_task_job(job_id, owner, state, msg)
        except Exception:
            traceback.print_exc()


def queue_state(limit=50):
    nowt = time.time()
    jobs, counts = db.task_queue_snapshot(limit=limit, now=nowt)
    return {"jobs": jobs, "counts": counts, "pending": counts["queued"], "due": counts["due"],
            "running": counts["running"],
            "concurrency": int(config_store.get("schedule", "concurrency", default=2))}


def cancel(job_id):
    job = db.get_task_job(job_id)
    if not job:
        return {"ok": False, "reason": "任务不存在"}
    result = db.cancel_task_job(job_id)
    if result == "cancelled":
        return {"ok": True, "state": result}
    if job["state"] == "running":
        return {"ok": False, "state": "running", "reason": "任务已开始执行，当前步骤无法撤回，请在执行结束后查看结果"}
    return {"ok": False, "state": job["state"], "reason": "该任务已结束"}


def retry(job_id):
    job = db.get_task_job(job_id)
    if not job:
        return {"ok": False, "reason": "任务不存在"}
    return enqueue([job["account_id"]], note="手动重试")
