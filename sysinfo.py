# -*- coding: utf-8 -*-
"""系统状态、连通性体检、数据库备份/恢复、日志清理。

全部只读或显式动作，不做任何自动破坏性操作；恢复前一定会先备份当前库。
"""
import glob
import os
import platform
import shutil
import sqlite3
import sys
import time
import uuid

import requests

import config_store
import db

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BACKUP_DIR = os.path.join(BASE_DIR, "data", "backups")
STARTED_AT = time.time()


def _read_first(path, default=None):
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except Exception:
        return default


def _meminfo():
    out = {}
    txt = _read_first("/proc/meminfo")
    if not txt:
        return out
    for line in txt.splitlines():
        k, _, v = line.partition(":")
        try:
            out[k.strip()] = int(v.strip().split()[0]) * 1024
        except Exception:
            pass
    total = out.get("MemTotal")
    avail = out.get("MemAvailable")
    if total:
        out["used_bytes"] = total - (avail or 0)
        out["total_bytes"] = total
        out["percent"] = round((total - (avail or 0)) * 100.0 / total, 1)
    return out


def _cpu_count():
    try:
        return len(os.sched_getaffinity(0))
    except Exception:
        return os.cpu_count() or 1


def _uptime_text(sec):
    sec = int(sec)
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return "%d 天 %d 小时 %d 分" % (d, h, m)
    if h:
        return "%d 小时 %d 分" % (h, m)
    return "%d 分 %d 秒" % (m, s)


def system_status():
    info = db.db_info()
    du = shutil.disk_usage(BASE_DIR)
    sched = {}
    try:
        import scheduler
        sched = {"running": bool(scheduler._sched and scheduler._sched.running),
                 "jobs": scheduler.next_run_times()}
    except Exception as e:
        sched = {"running": False, "error": str(e)[:200]}
    try:
        import main as _m
        version = getattr(_m, "APP_VERSION", "0.5.0")
    except Exception:
        version = "0.5.0"
    return {
        "app": {
            "version": version,
            "pid": os.getpid(),
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(STARTED_AT)),
            "uptime_seconds": int(time.time() - STARTED_AT),
            "uptime_text": _uptime_text(time.time() - STARTED_AT),
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "cwd": BASE_DIR,
        },
        "host": {
            "cpu_count": _cpu_count(),
            "load1": (os.getloadavg()[0] if hasattr(os, "getloadavg") else None),
            "mem": _meminfo(),
            "disk": {"total": du.total, "used": du.used, "free": du.free,
                     "percent": round(du.used * 100.0 / du.total, 1)},
        },
        "db": info,
        "scheduler": sched,
        "counts": db.db_info().get("tables", {}),
    }


# ---------------- 连通性体检 ----------------
def _timed(fn):
    t0 = time.time()
    try:
        ok, detail = fn()
    except Exception as e:
        ok, detail = False, str(e)[:200]
    return {"ok": bool(ok), "ms": int((time.time() - t0) * 1000), "detail": detail}


def _check_db():
    conn = db.get_conn()
    n = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
    conn.close()
    return True, "SQLite 可读写，账号 %d 条" % n


def _check_ams():
    r = requests.get("https://ams.game.qq.com/ams/userLoginSvr",
                     params={"a": "qqCodeToSession", "appid": "1104307008", "js_code": "healthcheck"},
                     timeout=8, proxies={"http": None, "https": None})
    return r.status_code < 500, "HTTP %s" % r.status_code


def _check_ulink():
    cfg = config_store.load()
    n = cfg["network"]
    url = (n["ulink_proxy_url"] + "/app/7335/1824be56cbeb29e7/index.php") if n["ulink_proxy_url"] \
        else "https://ulinkact.game.qq.com/app/7335/1824be56cbeb29e7/index.php"
    headers = {"X-Proxy-Key": n["ulink_proxy_key"]} if n["ulink_proxy_url"] else {}
    r = requests.post(url, json={"route": "Welfare/getTodayActInfo", "iActId": 8265,
                                 "sAppId": "ULINK-AKKJ-784060", "g_tk": 1842395457},
                      headers=headers, timeout=8, proxies={"http": None, "https": None})
    body = (r.text or "")[:120].replace("\n", " ")
    return r.status_code == 200, "HTTP %s %s" % (r.status_code, body)


def _check_scheduler():
    import scheduler
    jobs = scheduler.next_run_times()
    return bool(jobs), "%d 个定时任务" % len(jobs)


def health():
    checks = [
        {"name": "数据库", "key": "db", **_timed(_check_db)},
        {"name": "AMS 直连", "key": "ams", **_timed(_check_ams)},
        {"name": "ULink 通道", "key": "ulink", **_timed(_check_ulink)},
        {"name": "调度器", "key": "scheduler", **_timed(_check_scheduler)},
    ]
    return {"ok": all(c["ok"] for c in checks), "checks": checks,
            "at": time.strftime("%Y-%m-%d %H:%M:%S")}


# ---------------- 备份 / 恢复 ----------------
def _backup_name():
    return "hyrz-%s.db" % time.strftime("%Y%m%d-%H%M%S")


def backup(reason="manual"):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    name = _backup_name()
    path = os.path.join(BACKUP_DIR, name)
    src = sqlite3.connect(db.DB_PATH)
    dst = sqlite3.connect(path)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    keep = int(config_store.get("data", "backup_keep", default=7))
    files = sorted(glob.glob(os.path.join(BACKUP_DIR, "hyrz-*.db")))
    for old in files[:-keep] if keep > 0 else []:
        try:
            os.remove(old)
        except Exception:
            pass
    db.audit("数据库备份", name, "原因=%s 大小=%dB" % (reason, os.path.getsize(path)))
    return {"file": name, "path": path, "size": os.path.getsize(path), "reason": reason}


def list_backups():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    out = []
    for p in sorted(glob.glob(os.path.join(BACKUP_DIR, "hyrz-*.db")), reverse=True):
        st = os.stat(p)
        out.append({"file": os.path.basename(p), "size": st.st_size,
                    "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))})
    return out


def backup_path(name):
    """只允许取备份目录内的文件名，防目录穿越。"""
    if not name or "/" in name or "\\" in name or ".." in name:
        return None
    p = os.path.join(BACKUP_DIR, name)
    return p if os.path.isfile(p) else None


def restore(name=None, upload_path=None):
    """恢复数据库：先自动备份当前库，再用备份/上传文件覆盖，最后重建表结构。"""
    src = backup_path(name) if name else upload_path
    if not src or not os.path.isfile(src):
        raise FileNotFoundError("备份文件不存在")
    # 校验确实是 SQLite 且含 accounts 表
    chk = sqlite3.connect(src)
    try:
        tables = [r[0] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    finally:
        chk.close()
    if "accounts" not in tables:
        raise ValueError("文件不是有效的签到数据库（缺少 accounts 表）")
    safety = backup(reason="before-restore")
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(db.DB_PATH + suffix)
        except FileNotFoundError:
            pass
        except Exception:
            pass
    shutil.copyfile(src, db.DB_PATH)
    db.init_db()
    db.audit("数据库恢复", os.path.basename(src), "恢复前已备份 %s" % safety["file"])
    return {"restored_from": os.path.basename(src), "safety_backup": safety["file"]}


def new_temp_path(ext=".db"):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    return os.path.join(BACKUP_DIR, "upload-%s%s" % (uuid.uuid4().hex[:12], ext))


def cleanup_logs():
    days = int(config_store.get("data", "log_keep_days", default=90))
    n = db.purge_logs(days)
    db.audit("清理日志", "保留 %d 天" % days, "删除 %d 条" % n)
    return {"deleted": n, "keep_days": days}


def maybe_auto_backup():
    """每天首次启动/定时调用：满足间隔就备份一次。"""
    if not config_store.get("data", "auto_backup", default=True):
        return None
    every = int(config_store.get("data", "backup_every_days", default=1))
    files = list_backups()
    if files:
        newest = os.path.join(BACKUP_DIR, files[0]["file"])
        age_days = (time.time() - os.path.getmtime(newest)) / 86400.0
        if age_days < every:
            return None
    return backup(reason="auto")
