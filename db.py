# -*- coding: utf-8 -*-
"""
SQLite 数据层：账号 / 日志 / 每日状态 / 设置。
凭证以 Fernet 密文存 accounts.credential_enc，明文只在运行时解密、绝不落盘。
"""
import hashlib
import os
import json
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone, timedelta

from crypto_util import encrypt_str, decrypt_str, mask

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("HYRZ_DB", os.path.join(BASE_DIR, "data", "hyrz.db"))
# 凭证加密密钥：服务器走 FERNET_KEY 环境变量，开发走 config/fernet_key（与数据库分目录存放）
KEY_PATH = os.path.join(BASE_DIR, "config", "fernet_key")

_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    remark        TEXT NOT NULL DEFAULT '',
    platform      TEXT NOT NULL DEFAULT 'qc',      -- qc=QQ / wx=微信
    qq_uin        TEXT NOT NULL DEFAULT '',        -- 该登录态所属的 QQ 号（续期时按它切换 QQ）
    area          TEXT NOT NULL DEFAULT '',
    platId        TEXT NOT NULL DEFAULT '',
    partition     TEXT NOT NULL DEFAULT '',
    roleId        TEXT NOT NULL DEFAULT '',
    roleName      TEXT NOT NULL DEFAULT '',
    credential_enc TEXT NOT NULL DEFAULT '',       -- Fernet 密文（openid/access_token/g_tk 等）
    enabled       INTEGER NOT NULL DEFAULT 1,
    login_invalid INTEGER NOT NULL DEFAULT 0,      -- 0正常/1登录失效
    renew_rescan_required INTEGER NOT NULL DEFAULT 0, -- 快速登录凭证失效，暂停自动续期直到重新扫码
    renew_rescan_reason   TEXT NOT NULL DEFAULT '',
    renew_rescan_at       TEXT NOT NULL DEFAULT '',
    last_run_at   TEXT,
    last_status   TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS logs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id    INTEGER,
    account_remark TEXT,
    run_date      TEXT,       -- YYYY-MM-DD
    run_time      TEXT,       -- YYYY-MM-DD HH:MM:SS
    action        TEXT,       -- 签到/任务/活跃度/福利包/登录失效/更新凭证
    result        TEXT,       -- success / fail / login_invalid / skip / info
    detail        TEXT,
    created_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_logs_acc_date ON logs(account_id, run_date);

CREATE TABLE IF NOT EXISTS daily_status (
    account_id   INTEGER NOT NULL,
    run_date     TEXT NOT NULL,   -- YYYY-MM-DD
    status       TEXT NOT NULL DEFAULT 'pending',  -- success/fail/login_invalid/pending/running
    signed       INTEGER NOT NULL DEFAULT 0,
    tasks_done   INTEGER NOT NULL DEFAULT 0,
    integral     INTEGER NOT NULL DEFAULT 0,   -- 当日活跃积分（任务做完后重查到的值）
    detail       TEXT,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (account_id, run_date)
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 奖励台账：每条真实领取记一行（签到礼包按包拆分、任务奖励、活跃度档位、福利包）
CREATE TABLE IF NOT EXISTS reward_ledger (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  INTEGER,
    run_date    TEXT NOT NULL,
    kind        TEXT NOT NULL,      -- sign/task/tier/welfare
    name        TEXT NOT NULL DEFAULT '',
    package_id  TEXT NOT NULL DEFAULT '',
    count       INTEGER NOT NULL DEFAULT 1,
    source      TEXT NOT NULL DEFAULT '',
    detail      TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reward_acc_date ON reward_ledger(account_id, run_date);

-- 审计日志：登录、改配置、删账号、更新凭证等关键操作
CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    action     TEXT NOT NULL,
    target     TEXT NOT NULL DEFAULT '',
    detail     TEXT,
    ip         TEXT,
    created_at TEXT NOT NULL
);

-- 登录失败计数（按 IP），用于限次锁定
CREATE TABLE IF NOT EXISTS login_fail (
    ip       TEXT PRIMARY KEY,
    fails    INTEGER NOT NULL DEFAULT 0,
    locked_until REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

-- 代理池：密码独立 Fernet 加密；status=unknown/healthy/degraded/unhealthy
CREATE TABLE IF NOT EXISTS proxies (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL DEFAULT '',
    scheme          TEXT NOT NULL DEFAULT 'http',
    host            TEXT NOT NULL,
    port            INTEGER NOT NULL,
    username        TEXT NOT NULL DEFAULT '',
    password_enc    TEXT NOT NULL DEFAULT '',
    enabled         INTEGER NOT NULL DEFAULT 1,
    max_concurrency INTEGER NOT NULL DEFAULT 1,
    status          TEXT NOT NULL DEFAULT 'unknown',
    latency_ms      INTEGER,
    last_checked_at TEXT NOT NULL DEFAULT '',
    last_ok_at      TEXT,
    fail_count      INTEGER NOT NULL DEFAULT 0,
    config_version  INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

-- 代理并发租约：SQLite 持久化，TTL 后自动回收；不保存任何代理凭据
CREATE TABLE IF NOT EXISTS proxy_leases (
    lease_id     TEXT PRIMARY KEY,
    proxy_id     INTEGER NOT NULL,
    account_id   INTEGER NOT NULL,
    acquired_at  REAL NOT NULL,
    expires_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_proxy_leases_pid_exp ON proxy_leases(proxy_id, expires_at);
CREATE INDEX IF NOT EXISTS idx_proxy_leases_aid ON proxy_leases(account_id);

-- 定时计划：每日每账号一行，planned_at 持久化错峰后的执行时刻。
-- 进程重启后按 attempts 与重试点幂等补跑，不重复触发同一执行批次。
CREATE TABLE IF NOT EXISTS schedule_plans (
    run_date        TEXT NOT NULL,
    account_id      INTEGER NOT NULL,
    planned_at      REAL NOT NULL,
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_job_id     TEXT NOT NULL DEFAULT '',
    last_dispatched_at REAL,
    status          TEXT NOT NULL DEFAULT 'pending', -- pending/dispatched/done
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (run_date, account_id)
);
CREATE INDEX IF NOT EXISTS idx_schedule_plans_due ON schedule_plans(run_date, planned_at);

-- 持久化任务队列：进程重启后仍可恢复未终态作业。
-- 同一账号最多一个 queued/running 作业（由部分唯一索引保证）。
CREATE TABLE IF NOT EXISTS task_jobs (
    id              TEXT PRIMARY KEY,
    account_id      INTEGER NOT NULL,
    remark          TEXT NOT NULL DEFAULT '',
    role            TEXT NOT NULL DEFAULT '',
    note            TEXT NOT NULL DEFAULT '',
    state           TEXT NOT NULL DEFAULT 'queued', -- queued/running/success/fail/login_invalid/skipped/cancelled
    msg             TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    created_epoch   REAL NOT NULL,
    started_at      TEXT,
    finished_at     TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,      -- 真正开始执行的次数（含租约回收重跑）
    not_before      REAL NOT NULL,
    scheduled_for   TEXT NOT NULL DEFAULT '',
    lease_owner     TEXT NOT NULL DEFAULT '',
    lease_expires_at REAL,
    heartbeat_at    REAL,
    run_date        TEXT NOT NULL DEFAULT '',         -- 固定归属日期；定时=调度日，手动=首次认领日
    schedule_day    TEXT NOT NULL DEFAULT '',         -- 非空表示占用 schedule_plans 额度的定时作业
    budget_reserved INTEGER NOT NULL DEFAULT 0,
    budget_from     INTEGER NOT NULL DEFAULT 0,
    budget_to       INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_task_jobs_state_due ON task_jobs(state, not_before);
CREATE INDEX IF NOT EXISTS idx_task_jobs_created ON task_jobs(created_epoch);
CREATE UNIQUE INDEX IF NOT EXISTS idx_task_jobs_active_account
    ON task_jobs(account_id) WHERE state IN ('queued', 'running');
"""


# 统一按北京时间记录。服务器系统时区是 UTC，直接用 datetime.now() 会让日志时间差 8 小时、
# 并把北京时间 00:00~08:00 的执行记到前一天。
_TZ_CN = timezone(timedelta(hours=8))


def _now():
    return datetime.now(_TZ_CN).strftime("%Y-%m-%d %H:%M:%S")


def _today():
    return datetime.now(_TZ_CN).strftime("%Y-%m-%d")


def get_conn():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db():
    with _lock:
        conn = get_conn()
        conn.executescript(SCHEMA)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()]
        if "proxy_id" not in cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN proxy_id INTEGER NOT NULL DEFAULT 0")
        if "openid_hash" not in cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN openid_hash TEXT NOT NULL DEFAULT ''")
        # 存量账号回填 openid 指纹，扫码登录时才能识别为同一账号并刷新凭证而不是重复建号
        for row in conn.execute("SELECT id, credential_enc FROM accounts WHERE openid_hash=''").fetchall():
            try:
                plain = json.loads(decrypt_str(row[1], KEY_PATH))
                conn.execute("UPDATE accounts SET openid_hash=? WHERE id=?",
                             (openid_hash(plain.get("openid")), row[0]))
            except Exception:
                pass
        if "link_token" not in cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN link_token TEXT NOT NULL DEFAULT ''")
        # QQ 小程序账号归属：后续静默取码必须切到同一个 QQ，不能只看有账号到期就逐个 QQ 取码。
        if "qq_uin" not in cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN qq_uin TEXT NOT NULL DEFAULT ''")
        # 老数据兼容：扫码时生成的备注为「QQ+QQ号」，仅在格式完全匹配时回填。
        # 其它备注（含昵称、手工标签）不猜，由 PUT /api/accounts/{id} 显式补 qq_uin。
        for row in conn.execute("SELECT id, remark FROM accounts WHERE qq_uin=''").fetchall():
            m = re.fullmatch(r"QQ(\d{5,12})", str(row[1] or "").strip())
            if m:
                conn.execute("UPDATE accounts SET qq_uin=? WHERE id=?", (m.group(1), row[0]))
        # 凭证签发时间：用来观察 token 实际能活多久（wx 24h 可续期，qc/qqmini 无续期）
        if "token_issued_at" not in cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN token_issued_at TEXT NOT NULL DEFAULT ''")
            conn.execute("UPDATE accounts SET token_issued_at=created_at WHERE token_issued_at=''")
        # QQ 快速登录凭证失效是 QQ 客户端侧的登录态问题：后台暂停对该账号的自动续期，
        # 等用户重新扫码入库新登录态后再自动清除；与业务 access_token 的 login_invalid 分开记录。
        if "renew_rescan_required" not in cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN renew_rescan_required INTEGER NOT NULL DEFAULT 0")
        if "renew_rescan_reason" not in cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN renew_rescan_reason TEXT NOT NULL DEFAULT ''")
        if "renew_rescan_at" not in cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN renew_rescan_at TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_acc_openid_role ON accounts(openid_hash, roleId)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_acc_link ON accounts(link_token)")
        # 每日活跃积分（老库补列）
        dcols = [r[1] for r in conn.execute("PRAGMA table_info(daily_status)").fetchall()]
        if "integral" not in dcols:
            conn.execute("ALTER TABLE daily_status ADD COLUMN integral INTEGER NOT NULL DEFAULT 0")
        # 调度额度与真实执行次数分离：旧库 attempts 表示已消耗的调度额度，
        # 迁移时原值保留且一次性复制到 budget_used，避免升级后重复派发。
        scols = [r[1] for r in conn.execute("PRAGMA table_info(schedule_plans)").fetchall()]
        if "budget_used" not in scols:
            conn.execute("ALTER TABLE schedule_plans ADD COLUMN budget_used INTEGER NOT NULL DEFAULT 0")
            conn.execute("UPDATE schedule_plans SET budget_used=attempts")
        # 代理配置代际：与 proxy_pool._ensure_proxy_schema 的懒迁移等价，新库直接建列、旧库只加列。
        pcols = [r[1] for r in conn.execute("PRAGMA table_info(proxies)").fetchall()]
        if pcols and "config_version" not in pcols:
            conn.execute("ALTER TABLE proxies ADD COLUMN config_version INTEGER NOT NULL DEFAULT 1")
        # 日志频道（签到/任务/福利/系统/安全）：老库补列并按 action 回填
        lcols = [r[1] for r in conn.execute("PRAGMA table_info(logs)").fetchall()]
        if "channel" not in lcols:
            conn.execute("ALTER TABLE logs ADD COLUMN channel TEXT NOT NULL DEFAULT ''")
        for row in conn.execute("SELECT id, action FROM logs WHERE channel='' OR channel IS NULL").fetchall():
            conn.execute("UPDATE logs SET channel=? WHERE id=?",
                         (channel_of(row[1]), row[0]))
        conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_channel ON logs(channel, run_date)")
        conn.commit()
        conn.close()


def openid_hash(openid):
    """不可逆指纹，用于扫码登录回调时按 openid 去重（不存明文 openid）。"""
    return hashlib.sha256(("hyrz:" + str(openid or "").strip().lower()).encode("utf-8")).hexdigest()


# ---------------- 账号 ----------------
def _account_row_to_dict(r):
    d = dict(r)
    d["qq_uin"] = str(d.get("qq_uin") or "")
    # 脱敏输出：credential_enc 不返回明文，仅返回「是否已配置」+ 关键字段脱敏预览
    enc = d.get("credential_enc") or ""
    preview = {}
    if enc:
        try:
            plain = json.loads(decrypt_str(enc, KEY_PATH))
            preview = {
                "openid": mask(plain.get("openid")),
                "access_token": mask(plain.get("access_token")),
                "has_credential": True,
            }
        except Exception:
            preview = {"has_credential": False, "error": "解密失败（密钥不匹配）"}
    d.pop("credential_enc", None)
    d["credential_preview"] = preview
    # 兼容层：面板前端统一用 last_result 表示「最近一次执行结果」
    d["last_result"] = d.get("last_status") or ""
    return d


def list_accounts(enabled=None, keyword=None):
    conn = get_conn()
    sql = "SELECT * FROM accounts WHERE 1=1"
    args = []
    if enabled is not None:
        sql += " AND enabled=?"
        args.append(1 if enabled else 0)
    if keyword:
        sql += " AND (remark LIKE ? OR roleName LIKE ? OR roleId LIKE ? OR partition LIKE ?)"
        k = "%" + keyword + "%"
        args += [k, k, k, k]
    sql += " ORDER BY id ASC"
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return [_account_row_to_dict(r) for r in rows]


def get_account(account_id):
    conn = get_conn()
    r = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
    conn.close()
    return _account_row_to_dict(r) if r else None


def _get_account_raw(account_id):
    """内部用：含 credential_enc 明文可解密的完整行。"""
    conn = get_conn()
    r = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
    conn.close()
    return dict(r) if r else None


def create_account(data):
    """data: remark/platform/area/platId/partition/roleId/roleName/credential(明文dict)/enabled"""
    cred = data.get("credential") or {}
    credential_enc = encrypt_str(json.dumps(cred, ensure_ascii=False), KEY_PATH) if cred else ""
    now = _now()
    proxy_id = int(data.get("proxy_id") or 0)
    conn = get_conn()
    conn.isolation_level = None
    try:
        # 校验目标代理与写入绑定放在同一写事务，防止并发“创建账号 / 停用代理”留下停用绑定。
        conn.execute("BEGIN IMMEDIATE")
        if proxy_id and not conn.execute("SELECT 1 FROM proxies WHERE id=? AND enabled=1", (proxy_id,)).fetchone():
            conn.execute("ROLLBACK")
            raise ValueError("代理不存在或已停用")
        cur = conn.execute(
            """INSERT INTO accounts
               (remark, platform, qq_uin, area, platId, partition, roleId, roleName,
                credential_enc, enabled, login_invalid, created_at, updated_at, token_issued_at, proxy_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,0,?,?,?,?)""",
            (data.get("remark", ""), data.get("platform", "qc"),
             str(data.get("qq_uin", "") or ""),
             str(data.get("area", "")), str(data.get("platId", "")),
             str(data.get("partition", "")), str(data.get("roleId", "")),
             data.get("roleName", ""), credential_enc,
             1 if data.get("enabled", 1) else 0, now, now, now if cred else "", proxy_id))
        aid = cur.lastrowid
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
    add_log(aid, data.get("remark", ""), "创建账号", "info", "账号已创建")
    return aid


def create_role_account(ohash, data, link_token=""):
    """一次性扫码链接入库：总是新建账号（不按 openid+roleId 去重），并记录来源链接。返回 (id, True)。"""
    aid = create_account(data)
    conn = get_conn()
    conn.execute("UPDATE accounts SET openid_hash=?, link_token=? WHERE id=?",
                 (ohash, link_token or "", aid))
    conn.commit()
    conn.close()
    if link_token:
        add_log(aid, data.get("remark", ""), "扫码链接", "info",
                "由一次性链接创建 token=%s…" % link_token[:8])
    return aid, True


def find_account_by_role(ohash, role_id):
    conn = get_conn()
    r = conn.execute("SELECT id FROM accounts WHERE openid_hash=? AND roleId=? ORDER BY id LIMIT 1",
                     (ohash, str(role_id))).fetchone()
    conn.close()
    return r[0] if r else None


def upsert_role_account(ohash, data):
    """扫码回调入库：同一 openid+roleId 已存在则刷新凭证并清除失效标记，否则新建。返回 (account_id, created)。"""
    aid = find_account_by_role(ohash, data.get("roleId"))
    if aid:
        patch = {"credential": data.get("credential"), "platform": data.get("platform", "qc"),
                 "login_invalid": 0}
        if data.get("qq_uin"):
            patch["qq_uin"] = data.get("qq_uin")
        update_account(aid, patch)
        return aid, False
    aid = create_account(data)
    conn = get_conn()
    conn.execute("UPDATE accounts SET openid_hash=? WHERE id=?", (ohash, aid))
    conn.commit()
    conn.close()
    return aid, True


def update_account(account_id, data):
    """支持部分更新；credential 为 None 表示不改凭证，为 dict 表示更新凭证。"""
    conn = get_conn()
    conn.isolation_level = None
    try:
        # 读取、验证、更新与旧租约清理由同一写事务完成；并发改绑或停用代理不会留下错误的绑定。
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        if not r:
            conn.execute("ROLLBACK")
            return False
        raw = dict(r)
        cred = data.get("credential")
        if cred is None:
            credential_enc = raw["credential_enc"]
        else:
            credential_enc = encrypt_str(json.dumps(cred, ensure_ascii=False), KEY_PATH) if cred else ""
        old_proxy_id = int(raw.get("proxy_id") or 0)
        proxy_id = old_proxy_id
        if data.get("proxy_id") is not None:
            proxy_id = int(data.get("proxy_id") or 0)
        if proxy_id and proxy_id != old_proxy_id:
            if not conn.execute("SELECT 1 FROM proxies WHERE id=? AND enabled=1", (proxy_id,)).fetchone():
                conn.execute("ROLLBACK")
                raise ValueError("代理不存在或已停用")
        # None 表示「本次不修改」：旧版前端/调用方没带 qq_uin 时不能把已有映射清空。
        qq_uin = raw.get("qq_uin") or ""
        if data.get("qq_uin") is not None:
            qq_uin = str(data.get("qq_uin") or "").strip()
        enabled = 1 if data.get("enabled", raw["enabled"]) else 0
        rescan_required = 1 if data.get(
            "renew_rescan_required", raw.get("renew_rescan_required", 0)) else 0
        rescan_reason = data.get("renew_rescan_reason", raw.get("renew_rescan_reason", "")) or ""
        rescan_at = data.get("renew_rescan_at", raw.get("renew_rescan_at", "")) or ""
        # 任何新登录态落盘（扫码入库/静默续期/手工更新凭证）都表示旧登录态已被替换，
        # 自动恢复自动续期。调用方显式给出状态字段时以调用方为准。
        if cred:
            if "renew_rescan_required" not in data:
                rescan_required = 0
                rescan_reason = ""
                rescan_at = ""
        conn.execute(
            """UPDATE accounts SET remark=?, platform=?, qq_uin=?, area=?, platId=?, partition=?,
               roleId=?, roleName=?, credential_enc=?, enabled=?, login_invalid=?, last_status=?,
               updated_at=?, token_issued_at=?, proxy_id=?,
               renew_rescan_required=?, renew_rescan_reason=?, renew_rescan_at=?
               WHERE id=?""",
            (data.get("remark", raw["remark"]),
             data.get("platform", raw["platform"]),
             qq_uin,
             str(data.get("area", raw["area"])),
             str(data.get("platId", raw["platId"])),
             str(data.get("partition", raw["partition"])),
             str(data.get("roleId", raw["roleId"])),
             data.get("roleName", raw["roleName"]),
             credential_enc,
             enabled,
             int(data.get("login_invalid", raw["login_invalid"])),
             data["last_status"] if "last_status" in data else (raw["last_status"] or ""),
             _now(),
             _now() if cred else (raw.get("token_issued_at") or ""), proxy_id,
             rescan_required, str(rescan_reason), str(rescan_at), account_id))
        # 改绑或停用后立即释放旧租约：既阻止继续占用旧代理并发槽，也让在途请求在下一次校验时失败。
        if proxy_id != old_proxy_id or not enabled:
            conn.execute("DELETE FROM proxy_leases WHERE account_id=?", (account_id,))
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
    if "credential" in data and data["credential"] is not None:
        add_log(account_id, data.get("remark", raw["remark"]),
                "更新凭证", "info", "凭证已更新")
    if cred and int(raw.get("renew_rescan_required") or 0):
        add_log(account_id, data.get("remark", raw["remark"]), "重新扫码", "success",
                "新登录态已入库，已清除「需要重新扫码」状态，恢复自动续期")
    return True


def delete_account(account_id):
    conn = get_conn()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM accounts WHERE id=?", (account_id,))
        conn.execute("DELETE FROM daily_status WHERE account_id=?", (account_id,))
        # 不保留无主租约，立即归还该账号占用的代理并发容量。
        conn.execute("DELETE FROM proxy_leases WHERE account_id=?", (account_id,))
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
    add_log(account_id, "", "删除账号", "info", "账号及每日状态已删除")


def set_account_run_result(account_id, status, login_invalid=0):
    conn = get_conn()
    conn.execute(
        "UPDATE accounts SET last_run_at=?, last_status=?, login_invalid=?, updated_at=? WHERE id=?",
        (_now(), status, 1 if login_invalid else 0, _now(), account_id))
    conn.commit()
    conn.close()


def get_account_credential(account_id):
    """内部用：解密返回账号凭证 dict（openid/access_token 等明文）。"""
    raw = _get_account_raw(account_id)
    if not raw or not raw.get("credential_enc"):
        return None
    return json.loads(decrypt_str(raw["credential_enc"], KEY_PATH))


# ---------------- 日志 ----------------
CHANNELS = ("签到", "任务", "福利", "系统", "安全")

_CHANNEL_RULES = (
    ("签到", ("签到", "活跃度")),
    ("任务", ("任务", "执行")),
    ("福利", ("福利包", "福利")),
    ("安全", ("登录", "密码", "凭证", "删除账号", "审计")),
    ("系统", ("调度", "配置", "系统", "备份", "账号")),
)


def channel_of(action):
    """把 action 归到 5 个频道之一：签到 / 任务 / 福利 / 系统 / 安全。"""
    a = str(action or "")
    for ch, keys in _CHANNEL_RULES:
        for k in keys:
            if k in a:
                return ch
    return "系统"


def add_log(account_id, remark, action, result, detail):
    now = _now()
    conn = get_conn()
    conn.execute(
        """INSERT INTO logs (account_id, account_remark, run_date, run_time, action, result, detail, created_at, channel)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (account_id, remark, _today(), now, action, result, _trunc(detail), now, channel_of(action)))
    conn.commit()
    conn.close()


def _trunc(s, n=800):
    s = str(s)
    return s if len(s) <= n else s[:n] + "..."


def _log_where(account_id=None, run_date=None, result=None, action=None,
               channel=None, keyword=None, date_from=None, date_to=None, after_id=None):
    where, args = " WHERE 1=1", []
    if account_id:
        where += " AND l.account_id=?"; args.append(account_id)
    if run_date:
        where += " AND l.run_date=?"; args.append(run_date)
    if date_from:
        where += " AND l.run_date>=?"; args.append(date_from)
    if date_to:
        where += " AND l.run_date<=?"; args.append(date_to)
    if result:
        where += " AND l.result=?"; args.append(result)
    if action:
        where += " AND l.action=?"; args.append(action)
    if channel:
        where += " AND l.channel=?"; args.append(channel)
    if after_id:
        where += " AND l.id>?"; args.append(after_id)
    if keyword:
        where += " AND (l.detail LIKE ? OR l.action LIKE ? OR l.account_remark LIKE ?)"
        kw = "%" + keyword + "%"
        args += [kw, kw, kw]
    return where, args


def list_logs(account_id=None, run_date=None, result=None, action=None,
              limit=200, offset=0, channel=None, keyword=None,
              date_from=None, date_to=None, after_id=None):
    conn = get_conn()
    # account_remark 是写日志时的历史备注；account_role 取账号当前角色名，供前端显示「备注 · 角色」
    where, args = _log_where(account_id, run_date, result, action, channel,
                             keyword, date_from, date_to, after_id)
    sql = ("SELECT l.*, a.roleName AS account_role FROM logs l "
           "LEFT JOIN accounts a ON a.id = l.account_id" + where +
           " ORDER BY l.id DESC LIMIT ? OFFSET ?")
    rows = conn.execute(sql, args + [limit, offset]).fetchall()
    total = conn.execute("SELECT COUNT(*) FROM logs l" + where, args).fetchone()[0]
    conn.close()
    return [dict(r) for r in rows], total


def log_dates(limit=90):
    conn = get_conn()
    rows = conn.execute("SELECT DISTINCT run_date FROM logs ORDER BY run_date DESC LIMIT ?",
                        (limit,)).fetchall()
    conn.close()
    return [r[0] for r in rows]


def iter_logs(account_id=None, run_date=None, result=None, action=None,
              channel=None, keyword=None, date_from=None, date_to=None, batch=500):
    """导出用：分批产出日志行，避免一次性把几十万行读进内存。"""
    conn = get_conn()
    where, args = _log_where(account_id, run_date, result, action, channel,
                             keyword, date_from, date_to)
    cur = conn.execute("SELECT l.*, a.roleName AS account_role FROM logs l "
                       "LEFT JOIN accounts a ON a.id = l.account_id" + where +
                       " ORDER BY l.id ASC", args)
    while True:
        rows = cur.fetchmany(batch)
        if not rows:
            break
        for r in rows:
            yield dict(r)
    conn.close()


def purge_logs(keep_days):
    """按保留天数清理日志，返回删除条数。"""
    if not keep_days or int(keep_days) <= 0:
        return 0
    cutoff = (datetime.now(_TZ_CN) - timedelta(days=int(keep_days))).strftime("%Y-%m-%d")
    conn = get_conn()
    cur = conn.execute("DELETE FROM logs WHERE run_date < ?", (cutoff,))
    n = cur.rowcount or 0
    conn.commit()
    conn.close()
    return n


# ---------------- 每日状态（幂等） ----------------
def upsert_daily_status(account_id, status="pending", signed=0, tasks_done=0, detail="",
                        integral=0, run_date=None):
    """写入某自然日的状态。success 为单调终态：失败/部分成功不得把它降级。

    run_date 由调用方在开始执行时固定并一路传入，不能在执行结束再取“今天”。
    旧调用不传 run_date 时仍写今天，向后兼容。
    """
    day = run_date or _today()
    conn = get_conn()
    conn.execute(
        """INSERT INTO daily_status (account_id, run_date, status, signed, tasks_done, integral, detail, updated_at)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(account_id, run_date) DO UPDATE SET
             status=CASE WHEN daily_status.status='success' THEN 'success' ELSE excluded.status END,
             signed=MAX(daily_status.signed, excluded.signed),
             tasks_done=MAX(daily_status.tasks_done, excluded.tasks_done),
             integral=CASE
                 WHEN daily_status.status='success' AND excluded.status!='success'
                 THEN daily_status.integral
                 WHEN excluded.status='success'
                 THEN MAX(daily_status.integral, excluded.integral)
                 ELSE excluded.integral END,
             detail=CASE
                 WHEN daily_status.status='success' AND excluded.status!='success'
                 THEN daily_status.detail ELSE excluded.detail END,
             updated_at=excluded.updated_at""",
        (account_id, day, status, int(signed or 0), int(tasks_done or 0), int(integral or 0),
         _trunc(detail), _now()))
    conn.commit()
    conn.close()


def get_daily_status(account_id, run_date=None):
    conn = get_conn()
    r = conn.execute(
        "SELECT * FROM daily_status WHERE account_id=? AND run_date=?",
        (account_id, run_date or _today())).fetchone()
    conn.close()
    return dict(r) if r else None


def today_failed_accounts():
    """今日尚未成功（需重试）的启用账号 id 列表。"""
    conn = get_conn()
    rows = conn.execute(
        """SELECT a.id FROM accounts a
           LEFT JOIN daily_status d ON a.id=d.account_id AND d.run_date=?
           WHERE a.enabled=1 AND (d.status IS NULL OR d.status NOT IN ('success','running'))
           ORDER BY a.id""",
        (_today(),)).fetchall()
    conn.close()
    return [r["id"] for r in rows]


def today_success_count():
    conn = get_conn()
    n = conn.execute(
        "SELECT COUNT(*) FROM daily_status WHERE run_date=? AND status='success'",
        (_today(),)).fetchone()[0]
    conn.close()
    return n


# ---------------- 调度计划（错峰 / 幂等补跑） ----------------
def get_schedule_plan(run_date, account_id):
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM schedule_plans WHERE run_date=? AND account_id=?",
            (run_date, int(account_id))).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def list_schedule_plans(run_date):
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM schedule_plans WHERE run_date=? ORDER BY planned_at, account_id",
            (run_date,)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def ensure_schedule_plan(run_date, account_id, planned_at):
    """插入当日计划；已存在不覆盖，保证重启/重复调用计划时刻稳定。"""
    conn = get_conn()
    try:
        conn.execute(
            """INSERT OR IGNORE INTO schedule_plans
               (run_date, account_id, planned_at, attempts, last_job_id,
                last_dispatched_at, status, updated_at)
               VALUES (?,?,?,0,'',NULL,'pending',?)""",
            (run_date, int(account_id), float(planned_at), _now()))
        conn.commit()
    finally:
        conn.close()
    return get_schedule_plan(run_date, account_id)


def update_schedule_plan(run_date, account_id, **fields):
    allowed = {"attempts", "budget_used", "last_job_id", "last_dispatched_at", "status"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return False
    updates["updated_at"] = _now()
    sets = ", ".join("%s=?" % k for k in updates)
    conn = get_conn()
    try:
        cur = conn.execute(
            "UPDATE schedule_plans SET %s WHERE run_date=? AND account_id=?" % sets,
            list(updates.values()) + [run_date, int(account_id)])
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_undispatched_schedule_plans(run_date):
    """配置变更后丢弃尚未派发的旧计划；已派发/重试过的保留以免重复执行。"""
    conn = get_conn()
    try:
        cur = conn.execute(
            """DELETE FROM schedule_plans WHERE run_date=? AND attempts=0 AND budget_used=0
               AND NOT EXISTS (SELECT 1 FROM task_jobs j
                               WHERE j.schedule_day=schedule_plans.run_date
                                 AND j.account_id=schedule_plans.account_id
                                 AND j.state IN ('queued','running'))""", (run_date,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


# ---------------- 持久化任务队列 / 执行租约 ----------------
def _fmt_epoch(ts):
    return datetime.fromtimestamp(float(ts), _TZ_CN).strftime("%Y-%m-%d %H:%M:%S")


def _job_dict(row):
    return dict(row) if row else None


def get_task_job(job_id):
    conn = get_conn()
    try:
        return _job_dict(conn.execute("SELECT * FROM task_jobs WHERE id=?", (str(job_id),)).fetchone())
    finally:
        conn.close()


def list_task_jobs(limit=100):
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM task_jobs ORDER BY created_epoch DESC, rowid DESC LIMIT ?",
            (max(1, int(limit)),)).fetchall()
    finally:
        conn.close()
    return [_job_dict(r) for r in rows]


def task_account_busy(conn, account_id):
    row = conn.execute(
        "SELECT id FROM task_jobs WHERE account_id=? AND state IN ('queued','running') LIMIT 1",
        (int(account_id),)).fetchone()
    return row["id"] if row else None


def create_task_job(account_id, remark="", role="", note="", not_before=None, now=None,
                    schedule_day="", run_date="", budget_reserved=0, budget_from=0,
                    budget_to=0, job_id=None):
    """手动任务入队。账号已有 queued/running 作业则返回 (None, 'busy')。"""
    nowt = time_now = (float(now) if now is not None else datetime.now(_TZ_CN).timestamp())
    job_id = str(job_id or uuid.uuid4())
    nb = float(not_before) if not_before is not None else nowt
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        busy = task_account_busy(conn, account_id)
        if busy:
            conn.rollback()
            return None, "busy"
        conn.execute(
            """INSERT INTO task_jobs
               (id, account_id, remark, role, note, state, msg, created_at, created_epoch,
                not_before, scheduled_for, run_date, schedule_day, budget_reserved,
                budget_from, budget_to, updated_at)
               VALUES (?,?,?,?,?,'queued','',?,?,?,?,?,?,?,?,?,?)""",
            (job_id, int(account_id), remark or "", role or "", note or "", _fmt_epoch(nowt), nowt,
             nb, _fmt_epoch(nb), run_date or "", schedule_day or "", int(budget_reserved or 0),
             int(budget_from or 0), int(budget_to or 0), _fmt_epoch(nowt)))
        conn.commit()
        return _job_dict(conn.execute("SELECT * FROM task_jobs WHERE id=?", (job_id,)).fetchone()), ""
    except sqlite3.IntegrityError:
        conn.rollback()
        return None, "busy"
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def enqueue_scheduled_job(run_date, account_id, allowed, planned_at, note="", now=None, job_id=None):
    """原子检查并预约调度额度、创建持久作业。

    同一事务里只有 budget_used < allowed 才能入队，并把 budget_used 直接推到 allowed：
    停机跨过多个重试点只生成一个作业；并发/重复 tick 不会重复预约。
    """
    nowt = float(now) if now is not None else datetime.now(_TZ_CN).timestamp()
    job_id = str(job_id or uuid.uuid4())
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        busy = task_account_busy(conn, account_id)
        if busy:
            conn.rollback()
            return None, "busy"
        plan = conn.execute(
            "SELECT * FROM schedule_plans WHERE run_date=? AND account_id=?",
            (run_date, int(account_id))).fetchone()
        if not plan:
            conn.rollback()
            return None, "no_plan"
        if plan["status"] == "done" or int(plan["budget_used"] or 0) >= int(allowed):
            conn.rollback()
            return None, "budget"
        used = int(plan["budget_used"] or 0)
        conn.execute(
            """UPDATE schedule_plans SET budget_used=?, status='dispatched',
               last_job_id=?, last_dispatched_at=?, updated_at=?
               WHERE run_date=? AND account_id=? AND budget_used=?""",
            (int(allowed), job_id, _fmt_epoch(nowt), _fmt_epoch(nowt), run_date,
             int(account_id), used))
        conn.execute(
            """INSERT INTO task_jobs
               (id, account_id, remark, role, note, state, msg, created_at, created_epoch,
                not_before, scheduled_for, run_date, schedule_day, budget_reserved,
                budget_from, budget_to, updated_at)
               VALUES (?,?,?,?,?,'queued','',?,?,?,?,?,?,1,?,?,?)""",
            (job_id, int(account_id), "", "自动", note or ("定时签到 %s" % run_date),
             _fmt_epoch(nowt), nowt, nowt, _fmt_epoch(max(nowt, float(planned_at))),
             run_date, run_date, used, int(allowed), _fmt_epoch(nowt)))
        conn.commit()
        return _job_dict(conn.execute("SELECT * FROM task_jobs WHERE id=?", (job_id,)).fetchone()), ""
    except sqlite3.IntegrityError:
        conn.rollback()
        return None, "busy"
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _release_schedule_tx(conn, job, nowt):
    """回滚定时作业尚未真正开始的额度预约（skip / queued cancel）。"""
    if not job or not job.get("schedule_day") or not int(job.get("budget_reserved") or 0):
        return
    plan = conn.execute(
        "SELECT * FROM schedule_plans WHERE run_date=? AND account_id=?",
        (job["schedule_day"], int(job["account_id"]))).fetchone()
    if not plan or plan["last_job_id"] != job["id"]:
        return
    daily = conn.execute(
        "SELECT status FROM daily_status WHERE account_id=? AND run_date=?",
        (int(job["account_id"]), job["schedule_day"])).fetchone()
    status = "done" if (daily and daily["status"] == "success") else "pending"
    attempts = int(plan["attempts"] or 0)
    # job.attempts 表示本任务被实际认领（开始执行）的次数；回滚至多减一次。
    if int(job.get("attempts") or 0) > 0:
        attempts -= 1
    conn.execute(
        """UPDATE schedule_plans SET budget_used=?, attempts=?, status=?, updated_at=?
           WHERE run_date=? AND account_id=?""",
        (int(job.get("budget_from") or 0), max(0, attempts), status, _fmt_epoch(nowt),
         job["schedule_day"], int(job["account_id"])))


def claim_next_task_job(owner, now=None, lease_seconds=30, max_running=None, exclude_ids=()):
    """认领一条到期 queued 任务，或回收租约已过期的 running 任务。

    attempts 仅在真正开始执行时增加；租约回收重跑不重复消耗 schedule_plans 的执行次数。
    """
    nowt = float(now) if now is not None else datetime.now(_TZ_CN).timestamp()
    lease = max(1.0, float(lease_seconds))
    excluded = tuple(str(x) for x in (exclude_ids or ()))
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if max_running is not None:
            # 已过期租约是待恢复任务，不占用并发槽；否则崩溃时跑满并发的进程
            # 重启后会永远卡在 running>=max_running，连自己的过期任务都无法回收。
            running = conn.execute(
                """SELECT COUNT(*) FROM task_jobs
                   WHERE state='running'
                     AND (lease_expires_at IS NULL OR lease_expires_at>?)""",
                (nowt,)).fetchone()[0]
            if running >= int(max_running):
                conn.rollback()
                return None
        where_excl = ""
        params = [nowt, nowt]
        if excluded:
            where_excl = " AND id NOT IN (%s)" % ",".join("?" * len(excluded))
            params.extend(excluded)
        row = conn.execute(
            """SELECT * FROM task_jobs
               WHERE ((state='queued' AND not_before<=?)
                      OR (state='running' AND lease_expires_at IS NOT NULL AND lease_expires_at<=?))
               """ + where_excl + """
               ORDER BY CASE WHEN state='queued' THEN 0 ELSE 1 END,
                        CASE WHEN state='queued' THEN not_before ELSE lease_expires_at END,
                        created_epoch, rowid
               LIMIT 1""", params).fetchone()
        if not row:
            conn.rollback()
            return None
        job = dict(row)
        job_id = job["id"]
        day = job["run_date"] or _fmt_epoch(nowt)[:10]
        expires = nowt + lease
        if job["state"] == "queued":
            conn.execute(
                """UPDATE task_jobs SET state='running', attempts=attempts+1,
                   run_date=?, started_at=COALESCE(started_at, ?), finished_at=NULL,
                   lease_owner=?, lease_expires_at=?, heartbeat_at=?, updated_at=?
                   WHERE id=? AND state='queued'""",
                (day, _fmt_epoch(nowt), owner, expires, nowt, _fmt_epoch(nowt), job_id))
            if job.get("schedule_day"):
                conn.execute(
                    """UPDATE schedule_plans SET attempts=attempts+1,
                       last_job_id=COALESCE(NULLIF(last_job_id,''), ?), updated_at=?
                       WHERE run_date=? AND account_id=?""",
                    (job_id, _fmt_epoch(nowt), job["schedule_day"], int(job["account_id"])))
        else:
            # 回收过期租约：持有者失联，只换租约/累计真实开始次数，不重复占调度预算。
            conn.execute(
                """UPDATE task_jobs SET lease_owner=?, lease_expires_at=?,
                   heartbeat_at=?, attempts=attempts+1, run_date=CASE
                       WHEN run_date='' THEN ? ELSE run_date END, updated_at=?
                   WHERE id=? AND state='running' AND lease_owner=? AND lease_expires_at<=?""",
                (owner, expires, nowt, day, _fmt_epoch(nowt), job_id, job["lease_owner"], nowt))
        row2 = conn.execute("SELECT * FROM task_jobs WHERE id=?", (job_id,)).fetchone()
        if not row2 or row2["lease_owner"] != owner or row2["state"] != "running":
            conn.rollback()
            return None
        conn.commit()
        return dict(row2)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def renew_task_job_lease(job_id, owner, lease_seconds=30, now=None):
    nowt = float(now) if now is not None else datetime.now(_TZ_CN).timestamp()
    conn = get_conn()
    try:
        cur = conn.execute(
            """UPDATE task_jobs SET lease_expires_at=?, heartbeat_at=?, updated_at=?
               WHERE id=? AND state='running' AND lease_owner=?""",
            (nowt + max(1.0, float(lease_seconds)), nowt, _fmt_epoch(nowt), str(job_id),
             str(owner)))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def task_job_owned(job_id, owner):
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT 1 FROM task_jobs WHERE id=? AND state='running' AND lease_owner=?",
            (str(job_id), str(owner))).fetchone()
        return bool(row)
    finally:
        conn.close()


def finish_task_job(job_id, owner, state, msg="", now=None):
    """按租约 owner CAS 结束作业；过期租约的前持有者不能覆盖新结果。"""
    nowt = float(now) if now is not None else datetime.now(_TZ_CN).timestamp()
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM task_jobs WHERE id=?", (str(job_id),)).fetchone()
        if (not row or row["state"] != "running" or row["lease_owner"] != str(owner)):
            conn.rollback()
            return False
        job = dict(row)
        conn.execute(
            """UPDATE task_jobs SET state=?, msg=?, finished_at=?, lease_owner='',
               lease_expires_at=NULL, heartbeat_at=NULL, updated_at=?
               WHERE id=? AND state='running' AND lease_owner=?""",
            (state, _trunc(msg), _fmt_epoch(nowt), _fmt_epoch(nowt), str(job_id), str(owner)))
        if state == "skipped":
            _release_schedule_tx(conn, job, nowt)
        elif state == "success" and job.get("schedule_day"):
            conn.execute(
                """UPDATE schedule_plans SET status='done', updated_at=?
                   WHERE run_date=? AND account_id=? AND last_job_id=?""",
                (_fmt_epoch(nowt), job["schedule_day"], int(job["account_id"]), str(job_id)))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def cancel_task_job(job_id, now=None):
    nowt = float(now) if now is not None else datetime.now(_TZ_CN).timestamp()
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM task_jobs WHERE id=?", (str(job_id),)).fetchone()
        if not row:
            conn.rollback()
            return None
        job = dict(row)
        if job["state"] == "queued":
            conn.execute(
                "UPDATE task_jobs SET state='cancelled', msg='已取消', finished_at=?, updated_at=? WHERE id=?",
                (_fmt_epoch(nowt), _fmt_epoch(nowt), str(job_id)))
            _release_schedule_tx(conn, job, nowt)
            conn.commit()
            return "cancelled"
        # 已开始的 HTTP 步骤不能强制撤回。不要写入看似已受理的取消描述，
        # 只允许真正尚未开始的 queued 作业取消。
        conn.rollback()
        return None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def task_queue_snapshot(limit=80, now=None):
    nowt = float(now) if now is not None else datetime.now(_TZ_CN).timestamp()
    jobs = list_task_jobs(limit)
    counts = {"queued": 0, "due": 0, "running": 0}
    conn = get_conn()
    try:
        for s in ("queued", "running"):
            counts[s] = conn.execute("SELECT COUNT(*) FROM task_jobs WHERE state=?", (s,)).fetchone()[0]
        counts["due"] = conn.execute(
            "SELECT COUNT(*) FROM task_jobs WHERE state='queued' AND not_before<=?", (nowt,)).fetchone()[0]
    finally:
        conn.close()
    return jobs, counts


# ---------------- 30 天热力图 ----------------
def daily_heatmap(days=30):
    """返回最近 days 天每天的签到成功账号数。"""
    conn = get_conn()
    rows = conn.execute(
        """SELECT run_date, COUNT(*) c FROM daily_status
           WHERE status='success' AND run_date >= date('now','-%d day')
           GROUP BY run_date ORDER BY run_date""" % days).fetchall()
    conn.close()
    return {r["run_date"]: r["c"] for r in rows}


def daily_series(days=30):
    """最近 days 天逐日统计：[{date, success, fail, signed, total}]，无数据的日期补 0。"""
    conn = get_conn()
    rows = conn.execute(
        """SELECT run_date,
                  SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS success,
                  SUM(CASE WHEN status IN ('fail','login_invalid') THEN 1 ELSE 0 END) AS fail,
                  SUM(signed) AS signed,
                  COUNT(*) AS total
           FROM daily_status
           WHERE run_date >= date('now','-%d day')
           GROUP BY run_date ORDER BY run_date""" % int(days)).fetchall()
    conn.close()
    got = {r["run_date"]: dict(r) for r in rows}
    out = []
    today = datetime.now(_TZ_CN)
    for i in range(int(days) - 1, -1, -1):
        day = (today - timedelta(days=i)).strftime("%Y-%m-%d")
        r = got.get(day) or {"success": 0, "fail": 0, "signed": 0, "total": 0}
        out.append({"date": day, "success": int(r["success"] or 0), "fail": int(r["fail"] or 0),
                    "signed": int(r["signed"] or 0), "total": int(r["total"] or 0)})
    return out


def today_status_map(run_date=None):
    """指定日期（默认今日）每个账号的状态行：{account_id: {status, signed, tasks_done, updated_at}}。"""
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM daily_status WHERE run_date=?", (run_date or _today(),)).fetchall()
    conn.close()
    return {r["account_id"]: dict(r) for r in rows}


# ---------------- 设置 ----------------
def get_setting(key, default=None):
    conn = get_conn()
    r = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return r["value"] if r else default


def set_setting(key, value):
    conn = get_conn()
    conn.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)))
    conn.commit()
    conn.close()


def db_info():
    """数据库自述：路径、大小、各表行数、时间跨度。供 /api/system 与设置页展示。"""
    def _size(p):
        try:
            return os.path.getsize(p)
        except OSError:
            return 0

    conn = get_conn()
    tables = {}
    for name in ("accounts", "logs", "daily_status", "settings", "reward_ledger", "audit_log"):
        try:
            tables[name] = conn.execute("SELECT COUNT(*) FROM %s" % name).fetchone()[0]
        except sqlite3.Error:
            tables[name] = None
    span = {"first_log": None, "last_log": None}
    try:
        row = conn.execute("SELECT MIN(created_at), MAX(created_at) FROM logs").fetchone()
        span = {"first_log": row[0], "last_log": row[1]}
    except sqlite3.Error:
        pass
    conn.close()
    return {
        "path": DB_PATH,
        "exists": os.path.exists(DB_PATH),
        "size_bytes": _size(DB_PATH),
        "wal_size_bytes": _size(DB_PATH + "-wal"),
        "tables": tables,
        "span": span,
        "engine": "SQLite (WAL)",
    }


# ---------------- 奖励台账 ----------------
def add_reward(account_id, kind, name, package_id="", count=1, source="", detail="", run_date=None):
    now = _now()
    conn = get_conn()
    conn.execute(
        """INSERT INTO reward_ledger (account_id, run_date, kind, name, package_id, count, source, detail, created_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (account_id, run_date or _today(), kind, name, str(package_id or ""),
         int(count or 1), source, _trunc(detail), now))
    conn.commit()
    conn.close()


def _reward_where(account_id=None, date_from=None, date_to=None, kind=None):
    where, args = " WHERE 1=1", []
    if account_id:
        where += " AND r.account_id=?"; args.append(account_id)
    if date_from:
        where += " AND r.run_date>=?"; args.append(date_from)
    if date_to:
        where += " AND r.run_date<=?"; args.append(date_to)
    if kind:
        where += " AND r.kind=?"; args.append(kind)
    return where, args


def list_rewards(account_id=None, date_from=None, date_to=None, kind=None,
                 limit=200, offset=0):
    conn = get_conn()
    where, args = _reward_where(account_id, date_from, date_to, kind)
    rows = conn.execute(
        "SELECT r.*, a.remark AS account_remark, a.roleName AS account_role "
        "FROM reward_ledger r LEFT JOIN accounts a ON a.id=r.account_id" + where +
        " ORDER BY r.id DESC LIMIT ? OFFSET ?", args + [limit, offset]).fetchall()
    total = conn.execute("SELECT COUNT(*) FROM reward_ledger r" + where, args).fetchone()[0]
    # 汇总：按类型与账号两个维度
    by_kind = [dict(r) for r in conn.execute(
        "SELECT r.kind AS k, COUNT(*) AS n, SUM(r.count) AS c FROM reward_ledger r" + where +
        " GROUP BY r.kind", args).fetchall()]
    by_account = [dict(r) for r in conn.execute(
        "SELECT r.account_id AS account_id, a.remark AS remark, a.roleName AS role, "
        "COUNT(*) AS n, SUM(r.count) AS c FROM reward_ledger r "
        "LEFT JOIN accounts a ON a.id=r.account_id" + where +
        " GROUP BY r.account_id ORDER BY n DESC", args).fetchall()]
    conn.close()
    return [dict(r) for r in rows], total, by_kind, by_account


def iter_rewards(account_id=None, date_from=None, date_to=None, kind=None, batch=500):
    conn = get_conn()
    where, args = _reward_where(account_id, date_from, date_to, kind)
    cur = conn.execute(
        "SELECT r.*, a.remark AS account_remark, a.roleName AS account_role "
        "FROM reward_ledger r LEFT JOIN accounts a ON a.id=r.account_id" + where +
        " ORDER BY r.id ASC", args)
    while True:
        rows = cur.fetchmany(batch)
        if not rows:
            break
        for r in rows:
            yield dict(r)
    conn.close()


# ---------------- 审计日志 ----------------
def audit(action, target="", detail="", ip=""):
    conn = get_conn()
    conn.execute("INSERT INTO audit_log (action, target, detail, ip, created_at) VALUES (?,?,?,?,?)",
                 (action, str(target or ""), _trunc(detail), ip or "", _now()))
    conn.commit()
    conn.close()


def list_audit(limit=200, offset=0, action=None):
    conn = get_conn()
    where, args = " WHERE 1=1", []
    if action:
        where += " AND action=?"; args.append(action)
    rows = conn.execute("SELECT * FROM audit_log" + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
                        args + [limit, offset]).fetchall()
    total = conn.execute("SELECT COUNT(*) FROM audit_log" + where, args).fetchone()[0]
    conn.close()
    return [dict(r) for r in rows], total


# ---------------- 登录失败限次 ----------------
def login_lock_remaining(ip):
    """返回剩余锁定秒数，0 表示未锁。"""
    import time
    conn = get_conn()
    row = conn.execute("SELECT locked_until FROM login_fail WHERE ip=?", (ip or "",)).fetchone()
    conn.close()
    if not row:
        return 0
    left = float(row[0] or 0) - time.time()
    return int(left) if left > 0 else 0


def record_login_fail(ip, max_fail=5, lock_minutes=15):
    """记一次失败；达到阈值则锁定。返回 (fails, lock_seconds)。"""
    import time as _t
    conn = get_conn()
    now = _now()
    row = conn.execute("SELECT fails FROM login_fail WHERE ip=?", (ip or "",)).fetchone()
    fails = (row[0] if row else 0) + 1
    lock = 0
    if fails >= int(max_fail):
        lock = int(lock_minutes) * 60
        conn.execute("INSERT OR REPLACE INTO login_fail (ip, fails, locked_until, updated_at) VALUES (?,?,?,?)",
                     (ip or "", 0, _t.time() + lock, now))
    else:
        conn.execute("INSERT OR REPLACE INTO login_fail (ip, fails, locked_until, updated_at) VALUES (?,?,?,?)",
                     (ip or "", fails, 0, now))
    conn.commit()
    conn.close()
    return fails, lock


def clear_login_fail(ip):
    conn = get_conn()
    conn.execute("DELETE FROM login_fail WHERE ip=?", (ip or "",))
    conn.commit()
    conn.close()


# ---------------- 账号详情 / 趋势 ----------------
def account_daily_history(account_id, days=30):
    """近 N 天签到状态，供账号详情与仪表盘趋势用。"""
    start = (datetime.now().astimezone() - timedelta(days=int(days) - 1)).strftime("%Y-%m-%d")
    conn = get_conn()
    rows = conn.execute(
        "SELECT run_date, status, signed, tasks_done, updated_at FROM daily_status "
        "WHERE account_id=? AND run_date>=? ORDER BY run_date ASC",
        (account_id, start)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def recent_logs_for_account(account_id, limit=30):
    return list_logs(account_id=account_id, limit=limit)[0]


def accounts_brief():
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, remark, roleName, enabled, login_invalid, last_run_at, last_result, platform, partition "
        "FROM accounts ORDER BY id ASC").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def today_stats():
    """仪表盘用：今日各状态计数（按账号）。"""
    conn = get_conn()
    today = _today()
    rows = conn.execute(
        "SELECT status, COUNT(*) AS n FROM daily_status WHERE run_date=? GROUP BY status",
        (today,)).fetchall()
    conn.close()
    out = {r["status"]: r["n"] for r in rows}
    return out


if __name__ == "__main__":
    init_db()
    print("DB initialized at", DB_PATH)
