# -*- coding: utf-8 -*-
"""离线耐久性自测：临时 SQLite、假时钟、假客户端；不访问真实业务/真实数据库。

运行：python tools/test_scheduler_durability.py
覆盖：重复 tick、错峰确定性、失败重试、跨午夜补跑合并、busy 不耗额度、
租约恢复、满并发崩溃恢复、skip/cancel 回滚、手动冲突、daily 单调、
跨午夜固定 run_date、热更配置、尾部账号重试、runner 幂等/部分失败。
"""
import os
import sys
import tempfile
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
from requests.exceptions import ConnectionError as ReqConnectionError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "vendor"))

TMP = tempfile.mkdtemp(prefix="hyrz_scheduler_test_")
os.environ["HYRZ_DB"] = os.path.join(TMP, "bootstrap.db")

import db  # noqa: E402
import checkin  # noqa: E402
import runner  # noqa: E402
import scheduler  # noqa: E402
import task_center  # noqa: E402

scheduler._schedule_cfg = scheduler._schedule_cfg
_orig_schedule_cfg = scheduler._schedule_cfg
CURRENT = {}

def _cfg(cfg=None):
    return _orig_schedule_cfg(cfg if cfg is not None else CURRENT)


scheduler._schedule_cfg = _cfg
_orig_ensure_workers = task_center.ensure_workers
task_center.ensure_workers = lambda: None  # 前半段只测状态机，禁止后台真跑

TZ = scheduler.TZ
_FUTURE = datetime.now(TZ).date() + timedelta(days=30)
DAY = _FUTURE.strftime("%Y-%m-%d")          # 始终晚于真实时钟，避免入队时间影响假时钟测试
NEXT = (_FUTURE + timedelta(days=1)).strftime("%Y-%m-%d")
DEFAULTS = {"enabled": True, "time": "23:00",
            "retries": ["23:05", "23:20", "23:45"],
            "jitter_min": 0, "jitter_max": 0, "window_minutes": 30,
            "concurrency": 3}
_serial = 0
PASSED = []


def dt(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)


def setcfg(**kw):
    raw = dict(DEFAULTS)
    raw.update(kw)
    CURRENT.clear()
    CURRENT["schedule"] = raw


def fresh(n=0, **kw):
    global _serial
    _serial += 1
    db.DB_PATH = os.path.join(TMP, "case_%03d.db" % _serial)
    db.init_db()
    scheduler._time_key = None
    setcfg(**kw)
    return insert_accounts(n) if n else []


def insert_accounts(n, enabled=True):
    conn = db.get_conn()
    ids = []
    for i in range(n):
        cur = conn.execute(
            "INSERT INTO accounts(remark,platform,roleName,enabled,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            ("测试%d" % (i + 1), "qc", "角色%d" % (i + 1), 1 if enabled else 0,
             "2026-12-01 00:00:00", "2026-12-01 00:00:00"))
        ids.append(cur.lastrowid)
    conn.commit()
    conn.close()
    return ids


def enable(aid, on=True):
    conn = db.get_conn()
    conn.execute("UPDATE accounts SET enabled=? WHERE id=?", (1 if on else 0, aid))
    conn.commit()
    conn.close()


def jobs(states=None):
    rows = db.list_task_jobs(limit=500)
    if states:
        rows = [r for r in rows if r["state"] in states]
    return rows


def plan(day, aid):
    return db.get_schedule_plan(day, aid)


def ok(label):
    PASSED.append(label)
    print("PASS", label)


# ---------- 调度状态机 ----------
def test_duplicate_tick_and_stagger():
    a, b = fresh(2, window_minutes=30)
    base = dt(DAY + " 23:00").timestamp()
    # rank0 planned 23:00，rank1 确定性落在第二个桶 [23:15,23:30)
    r1 = scheduler.tick(dt(DAY + " 23:25"))
    assert len(r1["dispatched"]) == 2, r1
    p0, p1 = plan(DAY, a), plan(DAY, b)
    assert p0["planned_at"] == base
    assert base + 15 * 60 <= p1["planned_at"] <= base + 30 * 60
    assert 0 < p1["planned_at"] - p0["planned_at"] < 30 * 60
    # 23:25 时 rank0 已过 23:05/23:20 两个重试点(额度3)，rank1 只过 23:20(额度2)
    assert p0["budget_used"] == 3 and p1["budget_used"] == 2
    assert p0["attempts"] == 0 and p1["attempts"] == 0
    snap = [(j["account_id"], j["state"], j["run_date"], j["schedule_day"]) for j in jobs()]
    assert len(snap) == 2 and all(x[1] == "queued" and x[2] == DAY and x[3] == DAY for x in snap), snap
    # 重复 tick（入队后尚未被认领）不产生新作业，不推进 budget/attempts
    r2 = scheduler.tick(dt(DAY + " 23:25"))
    r3 = scheduler.tick(dt(DAY + " 23:26"))
    assert not r2["dispatched"] and not r3["dispatched"]
    assert len(jobs()) == 2
    assert plan(DAY, a)["budget_used"] == 3 and plan(DAY, b)["budget_used"] == 2
    assert plan(DAY, a)["attempts"] == 0 and plan(DAY, b)["attempts"] == 0
    # 重启/再次 ensure 不改已保存计划时刻
    before = (p0["planned_at"], p1["planned_at"])
    scheduler.tick(dt(DAY + " 23:30"))
    assert (plan(DAY, a)["planned_at"], plan(DAY, b)["planned_at"]) == before
    assert len(jobs()) == 2
    ok("重复 tick 幂等、错峰确定性/窗口内、预算与执行计数分离")


def test_failure_retries_until_success():
    [a] = fresh(1, window_minutes=0)
    t0 = dt(DAY + " 23:00").timestamp()
    d = scheduler.tick(dt(DAY + " 23:00"))
    assert len(d["dispatched"]) == 1 and d["dispatched"][0]["attempts"] == 1
    j1 = jobs()[0]
    got = db.claim_next_task_job("ownerA", now=t0 + 1, lease_seconds=30)
    assert got and got["id"] == j1["id"] and got["attempts"] == 1
    assert plan(DAY, a)["attempts"] == 1 and plan(DAY, a)["budget_used"] == 1
    assert db.finish_task_job(j1["id"], "ownerA", "fail", "模拟失败", now=t0 + 2)
    # 同一重试点内失败不会立刻重排
    assert not scheduler.tick(dt(DAY + " 23:00"))["dispatched"]
    assert not scheduler.tick(dt(DAY + " 23:04"))["dispatched"]
    assert len(jobs()) == 1
    # 第二个重试点 23:05 -> 第2次执行
    d = scheduler.tick(dt(DAY + " 23:05"))
    assert len(d["dispatched"]) == 1 and d["dispatched"][0]["attempts"] == 2
    j2 = jobs(states={"queued"})[0]
    got = db.claim_next_task_job("ownerB", now=t0 + 6 * 60, lease_seconds=30)
    assert got and got["id"] == j2["id"] and got["attempts"] == 1
    assert db.finish_task_job(j2["id"], "ownerB", "fail", "第二次仍失败", now=t0 + 7 * 60)
    assert not scheduler.tick(dt(DAY + " 23:19"))["dispatched"]
    d = scheduler.tick(dt(DAY + " 23:20"))
    assert len(d["dispatched"]) == 1 and d["dispatched"][0]["attempts"] == 3
    j3 = jobs(states={"queued"})[0]
    got = db.claim_next_task_job("ownerC", now=t0 + 21 * 60, lease_seconds=30)
    assert got and got["id"] == j3["id"]
    db.upsert_daily_status(a, "success", signed=1, tasks_done=1, integral=10, detail="ok", run_date=DAY)
    assert db.finish_task_job(j3["id"], "ownerC", "success", "执行成功", now=t0 + 22 * 60)
    p = plan(DAY, a)
    assert p["attempts"] == 3 and p["budget_used"] == 3 and p["status"] == "done", p
    # 23:45 第四额度已到，但 daily success 后不再派发
    r = scheduler.tick(dt(DAY + " 23:45"))
    assert not r["dispatched"] and r["done"] == 1
    assert len(jobs()) == 3 and [j["state"] for j in jobs()] == ["success", "fail", "fail"]
    ok("失败跨重试点只按额度重排，成功后不再跑（尾部重试另测）")


def test_tail_account_retry_after_last_main_retry():
    accounts = fresh(6, window_minutes=30)  # rank5 planned=23:25，晚于最后一个“绝对”重试点23:20
    last = accounts[-1]
    # 23:26 首次运行；此时 rank5 的相对重试点尚未到（23:30/23:50/次日00:20）
    d = scheduler.tick(dt(DAY + " 23:26"))
    assert len(d["dispatched"]) == 6
    jlast = [j for j in jobs() if j["account_id"] == last][0]
    assert jlast["run_date"] == DAY and plan(DAY, last)["planned_at"] == dt(DAY + " 23:25").timestamp()
    assert plan(DAY, last)["budget_used"] == 1
    got = db.claim_next_task_job("lateA", now=dt(DAY + " 23:26").timestamp(), lease_seconds=30)
    assert got
    # 直接被认领的不一定是 last，这里按 last 单独推进：先清掉其他 queued 不影响 last
    db.finish_task_job(jlast["id"], "lateA", "fail", "非本约主") if jlast["id"] == got["id"] else None
    # 令 last 任务实际进入失败态：模拟 by owner 当前归属
    row = db.get_task_job(jlast["id"])
    if row["state"] == "queued":
        # 需要先认领 last：其他账号任务先取消，避免认领顺序干扰
        for other in jobs(states={"queued"}):
            if other["account_id"] != last:
                db.cancel_task_job(other["id"], now=dt(DAY + " 23:26").timestamp())
        got = db.claim_next_task_job("lateB", now=dt(DAY + " 23:26").timestamp(), lease_seconds=30)
        assert got and got["id"] == jlast["id"]
        assert db.finish_task_job(jlast["id"], "lateB", "fail", "尾部首次失败", now=dt(DAY + " 23:26").timestamp())
    else:
        # 若恰好先认领 last，用正确 owner 结束
        assert got["id"] == jlast["id"]
        assert db.finish_task_job(jlast["id"], "lateA", "fail", "尾部首次失败", now=dt(DAY + " 23:26").timestamp())
    # 23:29 未到相对重试点 23:25+5=23:30
    assert not [x for x in scheduler.tick(dt(DAY + " 23:29"))["dispatched"] if x["account_id"] == last]
    # 23:31 到点，last 第二次执行
    d = scheduler.tick(dt(DAY + " 23:31"))
    mine = [x for x in d["dispatched"] if x["account_id"] == last]
    assert len(mine) == 1 and mine[0]["attempts"] == 2
    assert plan(DAY, last)["budget_used"] == 2
    lastjobs = [j for j in jobs() if j["account_id"] == last]
    assert len(lastjobs) == 2 and sorted(j["state"] for j in lastjobs) == ["fail", "queued"]
    ok("窗口尾部账号晚于旧绝对重试点仍有自己的相对重试")


def test_restart_coalesces_all_retries_once():
    a, b = fresh(2, window_minutes=30)
    # 24h 计划：23:00 主时间，窗口30min，重试23:05/20/45(相对主时间 +5/+20/+45)
    # 停机直到次日00:05，三个重试点全过，但仍在昨日horizon(次日00:15)内
    r = scheduler.tick(dt(NEXT + " 00:05"))
    ydisp = [x for x in r["dispatched"] if x["run_date"] == DAY]
    assert len(ydisp) == 2 and all(x["attempts"] == 4 for x in ydisp), r
    for aid in (a, b):
        p = plan(DAY, aid)
        assert p["budget_used"] == 4 and p["attempts"] == 0 and p["status"] == "dispatched", p
        assert len([j for j in jobs() if j["account_id"] == aid and j["run_date"] == DAY]) == 1
    # 重启后的重复 tick / 同批次再次唤醒，不连环补跑
    assert not [x for x in scheduler.tick(dt(NEXT + " 00:10"))["dispatched"] if x["run_date"] == DAY]
    assert len(jobs()) == 2
    assert all(j["run_date"] == DAY for j in jobs())
    # 今天(新调度日)的计划已创建，等待各自的未来时刻；不会把昨天的重试记到今天
    assert plan(NEXT, a)["budget_used"] == 0 and plan(NEXT, b)["budget_used"] == 0
    # horizon 之后不再补昨天：明确边界，避免次日整天重复做昨日任务
    r = scheduler.tick(dt(NEXT + " 00:20"))
    assert not [x for x in r["dispatched"] if x["run_date"] == DAY]
    assert len(jobs()) == 2
    ok("停机跨多个重试点合并为一次补跑、重复唤醒幂等、跨午夜归属昨日")


def test_busy_does_not_consume_budget():
    a, b = fresh(2, window_minutes=0)
    t0 = dt(DAY + " 23:00").timestamp()
    assert len(scheduler.tick(dt(DAY + " 23:00"))["dispatched"]) == 2
    jobs_before = {j["account_id"]: j["id"] for j in jobs()}
    # 23:05 第二个额度到了，但两个账号仍被 queued 任务占用：busy 不耗额度
    r = scheduler.tick(dt(DAY + " 23:05"))
    assert not r["dispatched"] and sorted(r["skipped_busy"]) == sorted([a, b]), r
    assert plan(DAY, a)["budget_used"] == 1 and plan(DAY, b)["budget_used"] == 1
    assert len(jobs()) == 2
    # 只结束 a 的失败；a 下个 tick 可重排到额度2；b 仍占用不重排
    got = db.claim_next_task_job("ownerA", now=t0 + 5 * 60 + 1, lease_seconds=30)
    assert got and got["id"] == jobs_before[a]  # a是较早入队
    assert db.finish_task_job(got["id"], "ownerA", "fail", "失败", now=t0 + 5 * 60 + 2)
    r = scheduler.tick(dt(DAY + " 23:05"))
    assert [x["account_id"] for x in r["dispatched"]] == [a] and r["dispatched"][0]["attempts"] == 2, r
    assert r["skipped_busy"] == [b]
    assert plan(DAY, a)["budget_used"] == 2 and plan(DAY, b)["budget_used"] == 1
    assert len([j for j in jobs() if j["account_id"] == a]) == 2
    assert len([j for j in jobs() if j["account_id"] == b]) == 1
    ok("busy/queued 占用不耗额度；释放后的失败账号在已到重试点补一次")


def test_skip_and_cancel_rollback_only_unstarted_budget():
    [a] = fresh(1, window_minutes=0)
    t0 = dt(DAY + " 23:00").timestamp()
    assert len(scheduler.tick(dt(DAY + " 23:00"))["dispatched"]) == 1
    j1 = jobs()[0]
    got = db.claim_next_task_job("ownerA", now=t0, lease_seconds=30)
    assert got["id"] == j1["id"]
    enable(a, False)
    assert db.finish_task_job(j1["id"], "ownerA", "skipped", "停用", now=t0 + 1)
    p = plan(DAY, a)
    assert p["budget_used"] == 0 and p["attempts"] == 0 and p["status"] == "pending", p
    # 停用期间不重排
    assert not scheduler.tick(dt(DAY + " 23:00"))["dispatched"]
    # 同一天内重新启用，可再次获得主时间额度
    enable(a, True)
    d = scheduler.tick(dt(DAY + " 23:00"))
    assert len(d["dispatched"]) == 1 and d["dispatched"][0]["attempts"] == 1
    p = plan(DAY, a)
    assert p["budget_used"] == 1 and p["attempts"] == 0 and p["status"] == "dispatched"
    j2 = db.get_task_job(d["dispatched"][0]["job_id"])
    # queued 取消同样回滚，且不会因取消又触发新任务（需下次 tick）
    assert db.cancel_task_job(j2["id"], now=t0 + 2) == "cancelled"
    p = plan(DAY, a)
    assert p["budget_used"] == 0 and p["attempts"] == 0 and p["status"] == "pending", p
    d = scheduler.tick(dt(DAY + " 23:00"))
    assert len(d["dispatched"]) == 1 and d["dispatched"][0]["attempts"] == 1
    assert len(jobs()) == 3 and sorted(j["state"] for j in jobs()) == ["cancelled", "queued", "skipped"]
    # 真正开始过的失败任务不会被取消/跳过回滚（失败保留已耗额度）
    j3 = db.get_task_job(d["dispatched"][0]["job_id"])
    got = db.claim_next_task_job("ownerC", now=t0 + 3, lease_seconds=30)
    assert got["id"] == j3["id"]
    assert db.finish_task_job(j3["id"], "ownerC", "fail", "失败", now=t0 + 4)
    p = plan(DAY, a)
    assert p["budget_used"] == 1 and p["attempts"] == 1
    ok("skip / queued cancel 回滚未实际开始的预约额度；停用不占额度、启用可恢复")


def test_manual_job_conflict_and_fixed_date():
    a, b = fresh(2, window_minutes=0)
    t0 = dt(DAY + " 23:00").timestamp()
    enq = task_center.enqueue([a], note="手动执行")
    assert len(enq["enqueued"]) == 1, enq
    manual_id = enq["enqueued"][0]["job_id"]
    # 手动 queued 与自动到点冲突：自动让路且不耗预算、不建第二条
    r = scheduler.tick(dt(DAY + " 23:00"))
    assert [x["account_id"] for x in r["dispatched"]] == [b] and r["skipped_busy"] == [a], r
    assert plan(DAY, a)["budget_used"] == 0 and plan(DAY, b)["budget_used"] == 1
    # 同账号再次手动入队被 busy 拒绝
    again = task_center.enqueue([a], note="重复手动")
    assert not again["enqueued"] and again["skipped"][0]["account_id"] == a
    # 手动任务无调度日；首次认领固定为当天
    got = db.claim_next_task_job("manualWorker", now=t0 + 1, lease_seconds=30)
    while got and got["id"] != manual_id:
        db.finish_task_job(got["id"], "manualWorker", "fail", "清场", now=t0 + 1)
        got = db.claim_next_task_job("manualWorker", now=t0 + 1, lease_seconds=30)
    assert got and got["id"] == manual_id
    row = db.get_task_job(manual_id)
    assert row["run_date"] == DAY and row["schedule_day"] == "" and row["budget_reserved"] == 0
    assert plan(DAY, a)["budget_used"] == 0 and plan(DAY, a)["attempts"] == 0
    # 手动失败不覆盖自动计划，也不消耗自动额度；释放后自动可正常补跑
    assert db.finish_task_job(manual_id, "manualWorker", "fail", "手动失败", now=t0 + 2)
    r = scheduler.tick(dt(DAY + " 23:00"))
    auto_a = [x for x in r["dispatched"] if x["account_id"] == a]
    assert len(auto_a) == 1 and auto_a[0]["attempts"] == 1, r
    rows = [j for j in jobs() if j["account_id"] == a]
    assert sorted(j["state"] for j in rows) == ["fail", "queued"]
    assert plan(DAY, a)["budget_used"] == 1
    ok("手动 queued/失败与自动冲突让路、不占自动额度；手动首次认领固定run_date")


def test_lease_recovery_and_stale_owner_fencing():
    [a] = fresh(1, window_minutes=0)
    t0 = dt(DAY + " 23:00").timestamp()
    scheduler.tick(dt(DAY + " 23:00"))
    job = jobs()[0]
    got1 = db.claim_next_task_job("A", now=t0, lease_seconds=30, max_running=1)
    assert got1 and got1["id"] == job["id"] and got1["attempts"] == 1 and got1["lease_owner"] == "A"
    assert plan(DAY, a)["attempts"] == 1 and plan(DAY, a)["budget_used"] == 1
    # 租约未过期：其他 worker 不可抢；A可续租
    assert db.claim_next_task_job("B", now=t0 + 10, lease_seconds=30) is None
    assert db.renew_task_job_lease(job["id"], "A", now=t0 + 10, lease_seconds=30)
    assert db.claim_next_task_job("B", now=t0 + 31, lease_seconds=30) is None
    # 续租后到 t0+41 才过期；B回收同一作业，不新建、不重复占计划执行次数
    got2 = db.claim_next_task_job("B", now=t0 + 41, lease_seconds=30)
    assert got2 and got2["id"] == job["id"] and got2["lease_owner"] == "B" and got2["attempts"] == 2
    p = plan(DAY, a)
    assert p["attempts"] == 1 and p["budget_used"] == 1 and len(jobs()) == 1
    # 旧持有者A醒来：owned=false、fencing finish=false，不能覆盖B的租约/终态
    assert not db.task_job_owned(job["id"], "A")
    assert not db.renew_task_job_lease(job["id"], "A", now=t0 + 42)
    assert not db.finish_task_job(job["id"], "A", "success", "旧结果", now=t0 + 43)
    assert db.get_task_job(job["id"])["state"] == "running" and db.get_task_job(job["id"])["lease_owner"] == "B"
    assert db.task_job_owned(job["id"], "B")
    db.upsert_daily_status(a, "success", signed=1, detail="B完成", run_date=DAY)
    assert db.finish_task_job(job["id"], "B", "success", "新结果", now=t0 + 44)
    assert db.get_task_job(job["id"])["state"] == "success" and db.get_task_job(job["id"])["msg"] == "新结果"
    assert plan(DAY, a)["status"] == "done"
    ok("租约续租/过期回收同一作业、旧owner fencing 生效、回收不重复占预算/计划次数")


def test_crash_full_concurrency_recovers_expired_jobs():
    aa = fresh(2, window_minutes=0)
    t0 = dt(DAY + " 23:00").timestamp()
    scheduler.tick(dt(DAY + " 23:00"))
    assert len(jobs()) == 2
    # 模拟进程崩溃前并发槽已跑满（max_running=2），两个租约均已过期
    first = db.claim_next_task_job("dead1", now=t0, lease_seconds=30, max_running=2)
    second = db.claim_next_task_job("dead2", now=t0, lease_seconds=30, max_running=2)
    assert first and second and first["id"] != second["id"]
    assert db.claim_next_task_job("dead3", now=t0, lease_seconds=30, max_running=2) is None
    # 新进程两个worker在租约过期后必须能回收；不能被两条过期running卡死并发上限
    r1 = db.claim_next_task_job("recover1", now=t0 + 31, lease_seconds=30, max_running=2)
    assert r1 and r1["id"] in (first["id"], second["id"]) and r1["lease_owner"] == "recover1", r1
    r2 = db.claim_next_task_job("recover2", now=t0 + 31, lease_seconds=30, max_running=2)
    assert r2 and r2["id"] in (first["id"], second["id"]) and r2["id"] != r1["id"], r2
    # 两条新租约均未过期且都已跑满预算；再认领不会重复生成/恢复任何任务
    assert db.claim_next_task_job("recover3", now=t0 + 31, lease_seconds=30, max_running=2) is None
    assert len(jobs()) == 2
    ok("满并发进程崩溃后过期租约不占并发槽，可自动恢复（修复前永久卡死）")


def test_cross_day_daily_is_monotonic_and_fixed_date():
    [a] = fresh(1, window_minutes=0)
    db.upsert_daily_status(a, "fail", signed=1, tasks_done=3, integral=10, detail="部分成功：首次", run_date=DAY)
    # 下一次早失败写回同一天：不得丢掉已记录的签到/任务计数
    db.upsert_daily_status(a, "fail", signed=0, tasks_done=0, integral=0, detail="重试早失败", run_date=DAY)
    row = db.get_daily_status(a, DAY)
    assert row["status"] == "fail" and row["signed"] == 1 and row["tasks_done"] == 3, row
    db.upsert_daily_status(a, "running", detail="重试开始", run_date=DAY)
    assert db.get_daily_status(a, DAY)["tasks_done"] == 3
    db.upsert_daily_status(a, "success", signed=1, tasks_done=1, integral=8, detail="成功", run_date=DAY)
    row = db.get_daily_status(a, DAY)
    # integral 是当前积分快照而非累计收益：成功写回最新成功快照8（不是此前失败时的10）
    assert row["status"] == "success" and row["signed"] == 1 and row["tasks_done"] == 3 and row["integral"] == 8, row
    # 后续手动失败/部分成功不得把自动或手动的当日 success 降级，也不改 detail/计数
    db.upsert_daily_status(a, "fail", signed=0, tasks_done=0, integral=0, detail="手动失败", run_date=DAY)
    row = db.get_daily_status(a, DAY)
    assert row["status"] == "success" and row["detail"] == "成功" and row["tasks_done"] == 3 and row["signed"] == 1 and row["integral"] == 8, row
    # 另一天完全独立
    db.upsert_daily_status(a, "fail", signed=0, tasks_done=1, detail="次日失败", run_date=NEXT)
    assert db.get_daily_status(a, NEXT)["status"] == "fail"
    assert db.get_daily_status(a, DAY)["status"] == "success"
    # tick 只认对应调度日的 success：次日失败不妨碍今日，亦不把昨日done降级
    db.ensure_schedule_plan(DAY, a, dt(DAY + " 23:00").timestamp())
    db.update_schedule_plan(DAY, a, status="done")
    r = scheduler.tick(dt(NEXT + " 23:00"))
    assert plan(DAY, a)["status"] == "done"
    assert [x["run_date"] for x in r["dispatched"] if x["account_id"] == a] == [NEXT]
    ok("daily success 单调不降级、tasks 高水位保留、跨日隔离、tick 按对应日判断")


def test_run_account_fixes_day_across_midnight():
    [a] = fresh(1, window_minutes=0)
    saved = (runner._do_run, runner.proxy_pool.lease, runner.checkin.wx_refresh_credential,
             runner.db.get_account_credential, db._today)

    @contextmanager
    def fake_lease(_aid):
        yield

    def fake_do(_aid, _remark, _cred, stats):
        # 模拟执行跨过北京时间午夜：结束时全局“今天”已是次日
        assert db._today() == NEXT
        stats["signed"] = 1
        stats["tasks_done"] = 2
        stats["integral"] = 15
        return "success", "跨午夜完成"

    try:
        runner._do_run = fake_do
        runner.proxy_pool.lease = fake_lease
        runner.checkin.wx_refresh_credential = lambda cred, account_id=None: (cred, False, "")
        runner.db.get_account_credential = lambda _aid: {
            "roleName": "测试角色", "partition": "1", "platId": "1", "openid": "o-test-openid"}
        db._today = lambda: NEXT
        status = runner.run_account(a, run_date=DAY)
        assert status == "success", status
        row = db.get_daily_status(a, DAY)
        assert row and row["status"] == "success" and row["signed"] == 1 and row["tasks_done"] == 2 and row["integral"] == 15, row
        assert db.get_daily_status(a, NEXT) is None
    finally:
        runner._do_run, runner.proxy_pool.lease, runner.checkin.wx_refresh_credential, \
            runner.db.get_account_credential, db._today = saved
    ok("runner 执行跨午夜仍把最终状态/计数写回认领时固定 run_date，不写次日")


def test_config_hot_apply_and_enable_disable():
    a, b = fresh(2, window_minutes=30)
    # apply_config 内部用真实系统时钟找“今天”的计划；本组用真实北京今天做热更
    real_day = datetime.now(TZ).strftime("%Y-%m-%d")
    # 22:00 先生成今天未到期旧计划
    r = scheduler.tick(datetime.now(TZ))
    assert not r["dispatched"] and r["waiting"] == 2
    old_b = plan(real_day, b)["planned_at"]
    # 模拟运行时已加载旧配置，然后热改为 23:10 + 窗口20m（不重启）
    scheduler._time_key = scheduler._timing_key(_cfg())
    setcfg(window_minutes=20, time="23:10", retries=["23:15", "23:30", "23:50"])
    scheduler.apply_config(CURRENT)
    # 未派发的旧计划被丢弃，重复tick按新配置确定性重建
    r = scheduler.tick(datetime.now(TZ))
    assert not r["dispatched"]
    new_a, new_b = plan(real_day, a), plan(real_day, b)
    assert new_a["budget_used"] == 0 and new_b["budget_used"] == 0
    assert new_a["planned_at"] == dt(real_day + " 23:10").timestamp(), new_a
    assert new_b["planned_at"] != old_b and new_a["planned_at"] <= new_b["planned_at"] <= dt(real_day + " 23:30").timestamp()
    # 已派发/已结束的旧计划不允许被热更删除或重新按新配置再跑
    r = scheduler.tick(dt(real_day + " 23:25"))
    assert len(r["dispatched"]) == 2
    jids = sorted(j["id"] for j in jobs())
    p_before = {aid: plan(real_day, aid)["planned_at"] for aid in (a, b)}
    setcfg(window_minutes=40, time="23:40", retries=["23:45", "23:55", "00:10"])
    scheduler.apply_config(CURRENT)
    assert sorted(j["id"] for j in jobs()) == jids
    assert {aid: plan(real_day, aid)["planned_at"] for aid in (a, b)} == p_before
    assert plan(real_day, a)["budget_used"] >= 1 and plan(real_day, b)["budget_used"] >= 1
    # 配置 enabled=false 热停：不再派发新的，也不删已有计划；再启用即时恢复
    [c] = fresh(1, window_minutes=0)
    scheduler._time_key = scheduler._timing_key(_cfg())
    setcfg(enabled=False)
    scheduler.apply_config(CURRENT)
    r = scheduler.tick(dt(real_day + " 23:00"))
    assert not r["enabled"] and not r["dispatched"] and plan(real_day, c) is None
    setcfg(enabled=True)
    scheduler.apply_config(CURRENT)
    r = scheduler.tick(dt(real_day + " 23:00"))
    assert r["enabled"] and len(r["dispatched"]) == 1 and plan(real_day, c)["budget_used"] == 1
    ok("配置时间/窗口/重试热更只重建未派发计划、已派发不重复；开关热生效")


def test_late_enable_gets_catchup_without_duplicate():
    a, b = fresh(2, window_minutes=30)
    enable(b, False)
    t0 = dt(DAY + " 23:00").timestamp()
    r = scheduler.tick(dt(DAY + " 23:00"))
    assert [x["account_id"] for x in r["dispatched"]] == [a]
    # b全程停用，未生成计划；23:50重新启用，恢复账号按当前确定性计划补跑一次，已跑a不重跑
    enable(b, True)
    r = scheduler.tick(dt(DAY + " 23:50"))
    assert [x["account_id"] for x in r["dispatched"]] == [b], r
    pb = plan(DAY, b)
    # 23:50时b的相对重试点=planned+5/20/45，至少多个已到期；一次预约到当前allowed
    expected = scheduler._allowed_attempts(pb["planned_at"], _cfg(), dt(DAY + " 23:50").timestamp())
    assert expected >= 2 and pb["budget_used"] == expected and pb["attempts"] == 0, pb
    jb = [j for j in jobs() if j["account_id"] == b]
    assert len(jb) == 1 and jb[0]["state"] == "queued"
    assert len([j for j in jobs() if j["account_id"] == a]) == 1
    r = scheduler.tick(dt(DAY + " 23:51"))
    assert not r["dispatched"] and len(jobs()) == 2
    ok("停用期间无执行、当天重新启用获得一次合并补跑，已成功/已排队账号不重复")


# ---------- runner 结果语义（假客户端） ----------
class FakeClient:
    handlers = {}
    last = None

    def __init__(self, cred, account_id=None):
        self.calls = []
        self.counts = defaultdict(int)
        FakeClient.last = self

    def _invoke(self, name, *args, **kw):
        self.counts[name] += 1
        self.calls.append((name, args, kw))
        h = self.handlers.get(name)
        if h is None:
            raise AssertionError("unexpected client call: %s%s%s" % (name, args, kw))
        return 0, h(self.counts[name], *args, **kw)


for _name in ("sign", "today_act_info", "task_done", "claim_task_reward",
              "welfare_status", "welfare_gift", "claim_act_tier",
              "article_list", "article_detail", "do_like", "user_lucky_draw"):
    setattr(FakeClient, _name, (lambda n: lambda self, *args, **kw: self._invoke(n, *args, **kw))(_name))


def ulink(jdata, msg="ok"):
    return {"iRet": 0, "sMsg": msg, "jData": jdata}


def ams(ret=0, msg="签到成功"):
    return {"modRet": {"ret": ret, "sMsg": msg, "jData": {"gift_list": []}}}


def run_do(handlers, modules=None):
    mods = {"sign": True, "tasks": True, "task_types": {}, "welfare": True, "tier": True}
    if modules:
        mods.update(modules)
    cfg = {"modules": mods}
    # runner.config_store 与 config_store 是同一模块；仅在本次假客户端调用内注入假配置
    runner.config_store.load = lambda: cfg
    FakeClient.handlers = handlers
    stats = {}
    status, detail = runner._do_run(1, "测试角色", {}, stats)
    return status, detail, stats, FakeClient.last


def run_runner_tests():
    saved = (runner.HyrzClient, runner.time.sleep, runner._log, runner._reward, runner.config_store.load)
    logs, rewards = [], []
    runner.HyrzClient = FakeClient
    runner.time.sleep = lambda _s: None
    runner._log = lambda aid, remark, action, result, detail: logs.append((action, result, detail))
    runner._reward = lambda *a, **k: rewards.append((a, k))
    try:
        empty_today = lambda cnt: ulink({"actIntegral": 0, "integralTaskList": [], "task": []})
        # 1) 签到业务失败：即使后续都成功也必须 fail
        status, detail, stats, _ = run_do({
            "sign": lambda cnt: ams(1, "活动繁忙"),
            "today_act_info": empty_today,
            "welfare_status": lambda cnt: ulink([]),
        })
        assert status == "fail" and "签到未成功" in detail and stats["signed"] == 0, (status, detail, stats)
        # 2) 已签到(100012) 幂等成功
        status, detail, stats, _ = run_do({
            "sign": lambda cnt: ams(100012, "今日已签到"),
            "today_act_info": empty_today,
            "welfare_status": lambda cnt: ulink([]),
        })
        assert status == "success" and stats["signed"] == 1, (status, detail, stats)
        # 3) 签到成功但 ULink 断网：需要任务/福利/档位时不得假成功
        def offline(cnt):
            raise ReqConnectionError("simulated offline")

        status, detail, stats, _ = run_do({"sign": lambda cnt: ams(), "today_act_info": offline})
        assert status == "fail" and "ULink不可达" in detail and stats.get("signed") == 1, (status, detail, stats)
        # 4) 仅签到模式，ULink断网可降级成功
        status, detail, stats, _ = run_do(
            {"sign": lambda cnt: ams(), "today_act_info": offline},
            {"tasks": False, "welfare": False, "tier": False})
        assert status == "success" and stats.get("signed") == 1, (status, detail, stats)
        # 5) 全模块关闭：无需签到，也无故障项
        status, detail, stats, _ = run_do({"today_act_info": empty_today},
                                          {"sign": False, "tasks": False, "welfare": False, "tier": False})
        assert status == "success" and stats.get("signed", 0) == 0, (status, detail, stats)
        # 6) 任务完成成功、领奖失败 -> 部分成功 fail，并保留 tasks_done
        task_idx = checkin.AUTO_TASKS[0]

        def today_partial(cnt):
            if cnt == 1:
                return ulink({"actIntegral": 10, "integralTaskList": [
                    {"index": task_idx, "name": "测试任务", "curDone": 0, "leftQual": 1}]})
            return ulink({"actIntegral": 10, "integralTaskList": [], "task": []})

        status, detail, stats, client = run_do({
            "sign": lambda cnt: ams(), "today_act_info": today_partial,
            "task_done": lambda cnt, idx: ulink({}, "完成成功"),
            "claim_task_reward": lambda cnt, idx: {"iRet": -1, "sMsg": "系统繁忙"},
            "welfare_status": lambda cnt: ulink([]),
        })
        assert status == "fail" and "部分成功" in detail and "失败项=1" in detail, (status, detail, stats)
        assert stats["signed"] == 1 and stats["tasks_done"] == 1, stats
        assert client.counts["task_done"] == 1 and client.counts["claim_task_reward"] == 1
        # 7) 重跑时任务已完成、奖励已领取：全部算幂等成功，不再报失败
        def today_done(cnt):
            if cnt == 1:
                return ulink({"actIntegral": 10, "integralTaskList": [
                    {"index": task_idx, "name": "测试任务", "curDone": 1, "leftQual": 1}]})
            return ulink({"actIntegral": 10, "integralTaskList": [], "task": []})

        status, detail, stats, client = run_do({
            "sign": lambda cnt: ams(100012, "今日已签到"), "today_act_info": today_done,
            "claim_task_reward": lambda cnt, idx: {"iRet": -1, "sMsg": "今日已领取"},
            "welfare_status": lambda cnt: ulink([]),
        })
        assert status == "success", (status, detail, stats)
        assert client.counts["task_done"] == 0 and client.counts["claim_task_reward"] == 1
        # 8) 福利领取失败 -> fail；已领取 -> 幂等 success
        welfare_item = lambda cnt: ulink([{"index": "free1", "name": "免费礼包", "leftQual": 1}])
        status, detail, stats, _ = run_do({
            "sign": lambda cnt: ams(), "today_act_info": empty_today,
            "welfare_status": welfare_item,
            "welfare_gift": lambda cnt, idx: {"iRet": -1, "sMsg": "系统繁忙"},
        })
        assert status == "fail" and "失败项=1" in detail, (status, detail, stats)
        status, detail, stats, _ = run_do({
            "sign": lambda cnt: ams(), "today_act_info": empty_today,
            "welfare_status": welfare_item,
            "welfare_gift": lambda cnt, idx: {"iRet": -1, "sMsg": "今日已领取"},
        })
        assert status == "success", (status, detail, stats)
        # 9) 档位首次失败、第二遍成功 -> 最终成功
        def today_tier(cnt):
            if cnt == 1:
                return ulink({"actIntegral": 20, "integralTaskList": [], "task": []})
            return ulink({"actIntegral": 20, "integralTaskList": [],
                          "task": [{"index": 0, "name": "档位0", "target": 10, "leftQual": 1}]})

        status, detail, stats, client = run_do({
            "sign": lambda cnt: ams(), "today_act_info": today_tier,
            "welfare_status": lambda cnt: ulink([]),
            "claim_act_tier": lambda cnt, idx: {"iRet": -1, "sMsg": "系统繁忙"} if cnt == 1 else ulink({}, "领取成功"),
        })
        assert status == "success" and client.counts["claim_act_tier"] == 2, (status, detail, stats)
        # 10) 档位两遍都失败 -> fail，不能吞错
        status, detail, stats, client = run_do({
            "sign": lambda cnt: ams(), "today_act_info": today_tier,
            "welfare_status": lambda cnt: ulink([]),
            "claim_act_tier": lambda cnt, idx: {"iRet": -1, "sMsg": "系统繁忙"},
        })
        assert status == "fail" and "失败项=1" in detail and stats["integral"] == 20, (status, detail, stats)
        assert client.counts["claim_act_tier"] == 2
        # 11) 登录失效传播：福利查询登录过期 -> login_invalid
        status, detail, stats, _ = run_do({
            "sign": lambda cnt: ams(), "today_act_info": empty_today,
            "welfare_status": lambda cnt: {"iRet": 101, "sMsg": "登录失效"},
        })
        assert status == "login_invalid", (status, detail, stats)

        # ---- 12) readArticle / like：真实接口行为 + 回查进度 + 领奖 ----
        def art_list(cnt, page=1, page_size=10):
            return ulink([{"articleInfo": {"id": "a%d" % (page * 10 + i), "likeStatus": 0}}
                          for i in range(3)])

        def today_content(cnt):
            if cnt == 1:
                return ulink({"actIntegral": 0, "integralTaskList": [
                    {"index": "readArticle", "name": "今日浏览1个帖子", "curDone": 0, "leftQual": 1, "target": 1},
                    {"index": "like", "name": "今日进行3次点赞", "curDone": 0, "leftQual": 1, "target": 3},
                ], "task": []})
            return ulink({"actIntegral": 30, "integralTaskList": [
                {"index": "readArticle", "name": "今日浏览1个帖子", "curDone": 1, "leftQual": 1, "target": 1},
                {"index": "like", "name": "今日进行3次点赞", "curDone": 3, "leftQual": 1, "target": 3},
            ], "task": []})

        like_calls = []

        def do_like(cnt, cid, op=1, content_type="ugc_article"):
            like_calls.append((cid, op, content_type))
            return ulink({})

        status, detail, stats, client = run_do({
            "sign": lambda cnt: ams(), "today_act_info": today_content,
            "article_list": art_list,
            "article_detail": lambda cnt, cid: ulink({"articleInfo": {"id": cid}}),
            "do_like": do_like,
            "claim_task_reward": lambda cnt, idx: ulink({}, "领取成功"),
            "welfare_status": lambda cnt: ulink([]),
        })
        assert status == "success", (status, detail, stats)
        assert client.counts["article_detail"] == 1 and client.counts["do_like"] == 3, client.counts
        assert like_calls == [("a10", 1, "ugc_article"), ("a11", 1, "ugc_article"), ("a12", 1, "ugc_article")], like_calls
        assert client.counts["task_done"] == 0, client.counts  # 内容任务不再走 taskDone
        assert client.counts["claim_task_reward"] == 2, client.counts
        assert stats["tasks_done"] == 2, stats

        # ---- 13) like 已点过一部分：只补足剩余次数，并跳过已点赞的帖子 ----
        like_calls = []

        def today_like_partial(cnt):
            if cnt == 1:
                return ulink({"actIntegral": 0, "integralTaskList": [
                    {"index": "like", "name": "今日进行3次点赞", "curDone": 1, "leftQual": 1, "target": 3},
                ], "task": []})
            return ulink({"actIntegral": 20, "integralTaskList": [
                {"index": "like", "name": "今日进行3次点赞", "curDone": 3, "leftQual": 1, "target": 3},
            ], "task": []})

        def art_list_mixed(cnt, page=1, page_size=10):
            if page == 1:
                return ulink([{"articleInfo": {"id": "b1", "likeStatus": 1}},
                              {"articleInfo": {"id": "b2", "likeStatus": 0}}])
            return ulink([{"articleInfo": {"id": "b3", "likeStatus": 0}},
                          {"articleInfo": {"id": "b4", "likeStatus": 0}}])

        status, detail, stats, client = run_do({
            "sign": lambda cnt: ams(), "today_act_info": today_like_partial,
            "article_list": art_list_mixed,
            "do_like": do_like,
            "claim_task_reward": lambda cnt, idx: ulink({}, "领取成功"),
            "welfare_status": lambda cnt: ulink([]),
        })
        assert status == "success" and stats["tasks_done"] == 1, (status, detail, stats)
        assert [c[0] for c in like_calls] == ["b2", "b3"], like_calls
        assert client.counts["claim_task_reward"] == 1, client.counts

        # ---- 14) 内容任务服务端未计入：不得领奖、不得假成功 ----
        def today_not_counted(cnt):
            return ulink({"actIntegral": 0, "integralTaskList": [
                {"index": "readArticle", "name": "今日浏览1个帖子", "curDone": 0, "leftQual": 1, "target": 1},
            ], "task": []})

        status, detail, stats, client = run_do({
            "sign": lambda cnt: ams(), "today_act_info": today_not_counted,
            "article_list": art_list,
            "article_detail": lambda cnt, cid: ulink({"articleInfo": {"id": cid}}),
            "claim_task_reward": lambda cnt, idx: ulink({}, "领取成功"),
            "welfare_status": lambda cnt: ulink([]),
        })
        assert status == "fail" and "失败项=1" in detail, (status, detail, stats)
        assert client.counts["claim_task_reward"] == 0 and stats["tasks_done"] == 0, (client.counts, stats)

        # ---- 15) 重跑：7 个 taskDone 任务已完成 -> 计入 tasks_done、不发 task_done ----
        done_tasks = [{"index": k, "name": k, "curDone": 1, "leftQual": 0}
                      for k in checkin.AUTO_TASKS]
        status, detail, stats, client = run_do({
            "sign": lambda cnt: ams(100012, "今日已签到"),
            "today_act_info": lambda cnt: ulink({"actIntegral": 110, "integralTaskList": done_tasks, "task": []}),
            "welfare_status": lambda cnt: ulink([]),
        })
        assert status == "success" and stats["tasks_done"] == len(checkin.AUTO_TASKS), (status, detail, stats)
        assert client.counts["task_done"] == 0 and client.counts["do_like"] == 0, client.counts

        # ---- 16) 活跃度积分抽奖：可抽且积分足够 -> 抽一次并记台账 ----
        def today_draw(cnt):
            return ulink({"actIntegral": 0, "integralTaskList": [], "task": [],
                          "icoIntegral": 250, "drawLotteryStatus": 1})

        status, detail, stats, client = run_do({
            "sign": lambda cnt: ams(), "today_act_info": today_draw,
            "welfare_status": lambda cnt: ulink([]),
            "user_lucky_draw": lambda cnt: ulink({"incId": 1, "iPackageId": 12345, "sPackageName": "随机忍玉"}, "抽奖成功"),
        })
        assert status == "success" and client.counts["user_lucky_draw"] == 1, (status, detail, stats)
        assert any(a and a[0][1] == "draw" for a in rewards), rewards[-3:]

        # ---- 17) 今日已抽（drawLotteryStatus=0）/ 积分不足 -> 不抽、不算失败 ----
        for ico, st, expect_draw in ((500, 0, 0), (80, 1, 0)):
            def today_nodraw(cnt, ico=ico, st=st):
                return ulink({"actIntegral": 0, "integralTaskList": [], "task": [],
                              "icoIntegral": ico, "drawLotteryStatus": st})

            status, detail, stats, client = run_do({
                "sign": lambda cnt: ams(), "today_act_info": today_nodraw,
                "welfare_status": lambda cnt: ulink([]),
                "user_lucky_draw": lambda cnt: (_ for _ in ()).throw(AssertionError("should not draw")),
            })
            assert status == "success" and client.counts["user_lucky_draw"] == 0, (status, detail, stats)

        # ---- 18) 抽奖失败 -> 失败项 +1；抽奖返回已抽过 -> 幂等成功 ----
        status, detail, stats, client = run_do({
            "sign": lambda cnt: ams(), "today_act_info": today_draw,
            "welfare_status": lambda cnt: ulink([]),
            "user_lucky_draw": lambda cnt: {"iRet": -1, "sMsg": "系统繁忙"},
        })
        assert status == "fail" and "失败项=1" in detail, (status, detail, stats)
        status, detail, stats, client = run_do({
            "sign": lambda cnt: ams(), "today_act_info": today_draw,
            "welfare_status": lambda cnt: ulink([]),
            "user_lucky_draw": lambda cnt: {"iRet": -1, "sMsg": "今日已抽奖"},
        })
        assert status == "success", (status, detail, stats)
        # draw 模块关闭 -> 不查不抽
        status, detail, stats, client = run_do({
            "sign": lambda cnt: ams(), "today_act_info": today_draw,
            "welfare_status": lambda cnt: ulink([]),
        }, {"draw": False})
        assert status == "success" and client.counts["user_lucky_draw"] == 0, (status, detail, stats)
    finally:
        runner.HyrzClient, runner.time.sleep, runner._log, runner._reward, runner.config_store.load = saved
    ok("runner：签到/ULink/任务领奖/福利/档位失败不再吞；已签到/已领取幂等成功；login_invalid传播")


def test_real_workers_with_fake_runner():
    """最后执行：真实 DB worker 线程 + 假 runner，不触网。"""
    aa = fresh(2, window_minutes=0, time="00:00", retries=["12:00", "13:00", "14:00"])
    calls = []
    saved_run = runner.run_account

    def fake_run(aid, run_date=None):
        calls.append((aid, run_date))
        return "success" if aid == aa[0] else "skip"

    runner.run_account = fake_run
    task_center.ensure_workers = _orig_ensure_workers
    try:
        # 固定在当天零点触发首次派发，避免测试在重试点之后运行时把
        # “补跑合并后预留多个额度”误判成首次执行就应只预留 1 个额度。
        # worker 本身仍用真实时间执行，不改变生产调度逻辑。
        today_start = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        r = scheduler.tick(today_start)
        assert len(r["dispatched"]) == 2, r
        deadline = time.time() + 10
        while time.time() < deadline:
            rows = [db.get_task_job(j["id"]) for j in jobs()]
            if len(rows) == 2 and all(x["state"] in ("success", "skipped", "fail", "login_invalid") for x in rows):
                break
            time.sleep(0.05)
        else:
            raise AssertionError("workers did not finish: %s" % jobs())
        by_aid = {x["account_id"]: x for x in rows}
        today = datetime.now(TZ).strftime("%Y-%m-%d")
        assert by_aid[aa[0]]["state"] == "success" and by_aid[aa[0]]["run_date"] == today, by_aid[aa[0]]
        assert by_aid[aa[1]]["state"] == "skipped" and by_aid[aa[1]]["run_date"] == today, by_aid[aa[1]]
        assert by_aid[aa[0]]["attempts"] == 1 and by_aid[aa[1]]["attempts"] == 1
        p1, p2 = plan(today, aa[0]), plan(today, aa[1])
        assert p1["attempts"] == 1 and p1["budget_used"] == 1 and p1["status"] == "done", p1
        assert p2["attempts"] == 0 and p2["budget_used"] == 0 and p2["status"] == "pending", p2
        assert len(calls) == 2 and all(d == today for _, d in calls)
        # 已成功/已skip后再次tick：成功的done不重排；skipped额度已回滚且账号启用会被重新排队
        # （真实定时器下会继续；这里只再tick一次确认不会在同一调用中重复执行成功账号）
        r2 = scheduler.tick()
        byaid2 = [x for x in r2["dispatched"] if x["account_id"] == aa[0]]
        assert not byaid2, r2
    finally:
        runner.run_account = saved_run
    ok("真实 DB worker 线程消费持久队列；runner success/skip 映射与 skip 回滚正确（假runner无网络）")


if __name__ == "__main__":
    test_duplicate_tick_and_stagger()
    test_failure_retries_until_success()
    test_tail_account_retry_after_last_main_retry()
    test_restart_coalesces_all_retries_once()
    test_busy_does_not_consume_budget()
    test_skip_and_cancel_rollback_only_unstarted_budget()
    test_manual_job_conflict_and_fixed_date()
    test_lease_recovery_and_stale_owner_fencing()
    test_crash_full_concurrency_recovers_expired_jobs()
    test_cross_day_daily_is_monotonic_and_fixed_date()
    test_run_account_fixes_day_across_midnight()
    test_config_hot_apply_and_enable_disable()
    test_late_enable_gets_catchup_without_duplicate()
    # 运行中作业不允许假装可取消：状态与说明保持真实，完成结果仍由 worker 落库。
    fresh(1)
    aid = db.list_accounts()[0]["id"]
    job = db.create_task_job(aid, "test", "", "取消语义", now=1000.0)[0]
    owner = "worker:cancel-test"
    claimed = db.claim_next_task_job(owner, now=1000.0, lease_seconds=60, max_running=1)
    assert claimed["id"] == job["id"]
    assert task_center.cancel(job["id"])["ok"] is False
    still = db.get_task_job(job["id"])
    assert still["state"] == "running" and still["msg"] == "", still
    assert db.finish_task_job(job["id"], owner, "success", "执行成功")
    done = db.get_task_job(job["id"])
    assert done["state"] == "success" and done["msg"] == "执行成功", done
    ok("运行中任务不被误导为可取消；worker 正常写回结果")
    run_runner_tests()
    test_real_workers_with_fake_runner()
    print("\nALL PASS (%d groups) — temp DB only: %s" % (len(PASSED), TMP))
