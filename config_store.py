# -*- coding: utf-8 -*-
"""配置中心：单一 JSON 配置（存 settings 表），默认值 + 深合并 + 原子写入 + 热生效。

原则：
- 未知键原样保留（升级后旧配置不丢字段，新版本新增键自动补默认值）。
- 写入走单事务 + 临时表替换，避免半截配置。
- apply() 把配置推给各模块（checkin 代理、scheduler 时间/并发、auth 会话时长），
  只有 scheduler 的时间点变更需要重建 job（内部自动完成，无需重启进程）。
"""
import copy
import json
import os
import re
import threading

import db

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

AUTO_TASK_KEYS = ["dynamicArticle", "goldHelper", "scrollRecord",
                  "actCalendar", "wallpaper", "ninja", "guestInfo",
                  "readArticle", "like"]

DEFAULTS = {
    "schedule": {
        "enabled": True,
        "time": "23:00",
        "retries": ["23:05", "23:20", "23:45"],
        "timezone": "Asia/Shanghai",
        "jitter_min": 2,
        "jitter_max": 8,
        "concurrency": 3,
        "window_minutes": 30,
    },
    "modules": {
        "sign": True,
        "tasks": True,
        "welfare": True,
        "draw": True,
        "task_types": {k: True for k in AUTO_TASK_KEYS},
    },
    "network": {
        "ulink_proxy_url": "",
        "ulink_proxy_key": "",
        "timeout": 20,
        "retries": 2,
    },
    "notify": {
        "enabled": False,
        "webhook_url": "",
        "serverchan_key": "",
        "telegram_token": "",
        "telegram_chat": "",
        "fail_threshold": 1,
    },
    "proxy_pool": {
        "health_check_enabled": True,
        "health_interval_minutes": 15,
        "health_url": "https://api.weixin.qq.com/",
        "health_timeout": 10,
        "failure_threshold": 3,
        "lease_ttl_seconds": 300,
        "lease_wait_seconds": 30,
    },
    "data": {
        "log_keep_days": 90,
        "auto_backup": True,
        "backup_every_days": 1,
        "backup_keep": 7,
    },
    "security": {
        "session_ttl_hours": 12,
        "max_login_fail": 5,
        "lock_minutes": 15,
    },
}

_lock = threading.Lock()


def _deep_merge(base, patch):
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _clamp_int(v, lo, hi, default):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def normalize(cfg):
    """把数值/时间格式收敛到安全范围，非法值回退默认，不抛异常。"""
    cfg = _deep_merge(DEFAULTS, cfg)
    s = cfg["schedule"]
    if not _TIME_RE.match(str(s.get("time", ""))):
        s["time"] = DEFAULTS["schedule"]["time"]
    retries = []
    for t in (s.get("retries") or []):
        t = str(t)
        if _TIME_RE.match(t):
            retries.append(t)
    s["retries"] = retries or list(DEFAULTS["schedule"]["retries"])
    s["jitter_min"] = _clamp_int(s.get("jitter_min"), 0, 300, 2)
    s["jitter_max"] = _clamp_int(s.get("jitter_max"), s["jitter_min"], 600, 8)
    s["concurrency"] = _clamp_int(s.get("concurrency"), 1, 20, 3)
    s["window_minutes"] = _clamp_int(s.get("window_minutes"), 0, 1440, 30)
    s["enabled"] = bool(s.get("enabled", True))

    m = cfg["modules"]
    for k in ("sign", "tasks", "welfare", "draw"):
        m[k] = bool(m.get(k, True))
    tt = m.get("task_types") or {}
    m["task_types"] = {k: bool(tt.get(k, True)) for k in AUTO_TASK_KEYS}

    n = cfg["network"]
    n["timeout"] = _clamp_int(n.get("timeout"), 3, 120, 20)
    n["retries"] = _clamp_int(n.get("retries"), 0, 5, 2)
    n["ulink_proxy_url"] = str(n.get("ulink_proxy_url") or "").strip().rstrip("/")
    n["ulink_proxy_key"] = str(n.get("ulink_proxy_key") or "").strip()

    pp = cfg["proxy_pool"]
    for key, lo, hi, dv in (("health_interval_minutes", 1, 1440, 15),
                            ("health_timeout", 1, 60, 10),
                            ("failure_threshold", 1, 100, 3),
                            ("lease_ttl_seconds", 10, 3600, 300),
                            ("lease_wait_seconds", 0, 300, 30)):
        pp[key] = _clamp_int(pp.get(key), lo, hi, dv)
    pp["health_url"] = str(pp.get("health_url") or "https://api.weixin.qq.com/").strip()
    pp["health_check_enabled"] = bool(pp.get("health_check_enabled", True))

    d = cfg["data"]
    d["log_keep_days"] = _clamp_int(d.get("log_keep_days"), 1, 3650, 90)
    d["backup_every_days"] = _clamp_int(d.get("backup_every_days"), 1, 30, 1)
    d["backup_keep"] = _clamp_int(d.get("backup_keep"), 1, 90, 7)
    d["auto_backup"] = bool(d.get("auto_backup", True))

    sec = cfg["security"]
    sec["session_ttl_hours"] = _clamp_int(sec.get("session_ttl_hours"), 1, 720, 12)
    sec["max_login_fail"] = _clamp_int(sec.get("max_login_fail"), 1, 50, 5)
    sec["lock_minutes"] = _clamp_int(sec.get("lock_minutes"), 1, 1440, 15)
    return cfg


def _env_fallback(cfg):
    """配置文件里留空时，用部署环境变量兜底（ULink 中转地址/密钥由 env 提供）。"""
    n = cfg["network"]
    if not n.get("ulink_proxy_url"):
        n["ulink_proxy_url"] = (os.environ.get("ULINK_PROXY_URL") or "").strip().rstrip("/")
    if not n.get("ulink_proxy_key"):
        n["ulink_proxy_key"] = (os.environ.get("ULINK_PROXY_KEY") or "").strip()
    return cfg


def load_stored():
    """数据库里实际保存的配置，不注入部署环境变量兜底。

    写路径必须以它为合并基线：若拿 load() 的 env 兜底值做 patch，任何一个无关字段
    被修改，都会把环境变量里的密钥顺手写进数据库，之后环境变量轮换将不再生效。
    """
    raw = db.get_setting("config_json")
    cfg = copy.deepcopy(DEFAULTS)
    if raw:
        try:
            cfg = _deep_merge(DEFAULTS, json.loads(raw))
        except Exception:
            pass
    return normalize(cfg)


def load():
    """运行时生效配置：已保存配置 + 部署环境变量兜底。"""
    return _env_fallback(load_stored())


def save(cfg):
    stored = normalize(cfg)
    with _lock:
        db.set_setting("config_json", json.dumps(stored, ensure_ascii=False, sort_keys=True))
    # 只落库调用方给出的值；env 兜底仅在运行时叠加，不回写数据库。
    effective = _env_fallback(copy.deepcopy(stored))
    apply(effective)
    return effective


def patch(p):
    return save(_deep_merge(load_stored(), p or {}))


def reset():
    return save(copy.deepcopy(DEFAULTS))


def get(*path, **kw):
    """cfg = get('schedule','time')；缺失返回 default。"""
    default = kw.get("default")
    cur = load()
    for p in path:
        if not isinstance(cur, dict) or p not in cur:
            return default
        cur = cur[p]
    return cur


def apply(cfg=None):
    """把配置推给运行时模块。任何一步失败都不影响其余步骤。"""
    cfg = cfg or load()
    # checkin：ULink 中转与超时
    try:
        import checkin
        n = cfg["network"]
        checkin.ULINK_PROXY_URL = n["ulink_proxy_url"]
        checkin.ULINK_PROXY_KEY = n["ulink_proxy_key"]
        checkin.HTTP_TIMEOUT = n["timeout"]
        checkin.HTTP_RETRIES = n["retries"]
    except Exception:
        pass
    # scheduler：时间点 / 抖动 / 并发 / 开关
    try:
        import scheduler
        scheduler.apply_config(cfg)
    except Exception:
        pass
    try:
        import proxy_pool
        proxy_pool.apply_config(cfg)
    except Exception:
        pass
    # auth：会话时长
    try:
        import auth
        auth.SESSION_TTL = cfg["security"]["session_ttl_hours"] * 3600
    except Exception:
        pass
    return True
