# -*- coding: utf-8 -*-
"""卡密系统：生成 / 校验 / 绑定 / 失效 / 统计 / 链接签名。

设计要点
- 卡密明文只在「批量生成」响应和「导出」里出现，库里存 Fernet 密文 + sha256 指纹。
- 日志/审计只记录卡密指纹前 8 位，不落明文。
- 校验失败按 IP 计数，超过阈值临时锁定。
- 卡密绑定后立即失效（status=bound），不能再次获取二维码或重复绑定。
- 扫码链接带 HMAC 签名，参数被改即拒绝。
"""
import base64
import hashlib
import hmac
import os
import secrets
import time
from datetime import datetime, timedelta

import db
import crypto_util

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
KEY_PATH = os.path.join(BASE_DIR, "config", "fernet_key")

# 卡密字符集：去掉 0/O/1/I/L 等易混字符
ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
CODE_PREFIX = "HYRZ"
SEG_LEN = 4
SEG_COUNT = 4

STATUS_TEXT = {
    "unused": "未使用",
    "active": "使用中",
    "bound": "已绑定",
    "expired": "已过期",
    "disabled": "已禁用",
}

MAX_FAIL = 8          # 同一 IP 连续失败上限
LOCK_SECONDS = 600    # 锁定时长


# ---------------------------------------------------------------- 基础

def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse(ts):
    try:
        return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _ts_after(days):
    return (datetime.now() + timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M:%S")


SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    code_hash         TEXT NOT NULL UNIQUE,
    code_enc          TEXT NOT NULL DEFAULT '',
    code_mask         TEXT NOT NULL DEFAULT '',
    plan_days         INTEGER NOT NULL DEFAULT 30,
    note              TEXT NOT NULL DEFAULT '',
    channel           TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'unused',
    valid_days        INTEGER NOT NULL DEFAULT 0,
    batch_id          TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL DEFAULT '',
    expires_at        TEXT NOT NULL DEFAULT '',
    bound_at          TEXT NOT NULL DEFAULT '',
    bound_account_id  INTEGER,
    bound_openid_hash TEXT NOT NULL DEFAULT '',
    bound_role_id     TEXT NOT NULL DEFAULT '',
    bound_role_name   TEXT NOT NULL DEFAULT '',
    service_until     TEXT NOT NULL DEFAULT '',
    ticket            TEXT NOT NULL DEFAULT '',
    last_verify_at    TEXT NOT NULL DEFAULT '',
    verify_count      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_cards_status ON cards(status);
CREATE INDEX IF NOT EXISTS idx_cards_hash ON cards(code_hash);
CREATE INDEX IF NOT EXISTS idx_cards_ticket ON cards(ticket);

CREATE TABLE IF NOT EXISTS card_fail (
    ip           TEXT PRIMARY KEY,
    fails        INTEGER NOT NULL DEFAULT 0,
    locked_until REAL NOT NULL DEFAULT 0,
    updated_at   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS card_audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    action     TEXT NOT NULL DEFAULT '',
    card_id    INTEGER,
    card_mask  TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT '',
    ip         TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_card_audit_action ON card_audit(action);
"""


def init():
    conn = db.get_conn()
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- 编码

def normalize(code):
    """统一大小写、去分隔符，避免用户输入空格/小写导致误判。"""
    return "".join(ch for ch in (code or "").upper() if ch.isalnum())


def code_hash(code):
    return hashlib.sha256(("hyrz-card:" + normalize(code)).encode("utf-8")).hexdigest()


def gen_code():
    segs = []
    for _ in range(SEG_COUNT):
        segs.append("".join(secrets.choice(ALPHABET) for _ in range(SEG_LEN)))
    return CODE_PREFIX + "-" + "-".join(segs)


def mask_code(code):
    c = normalize(code)
    if len(c) <= 8:
        return c[:2] + "****"
    return c[:4] + "****" + c[-4:]


def _enc(code):
    try:
        return crypto_util.encrypt_str(code, KEY_PATH)
    except Exception:
        return ""


def _dec(enc):
    try:
        return crypto_util.decrypt_str(enc, KEY_PATH)
    except Exception:
        return ""


# ---------------------------------------------------------------- 链接签名

def secret_file():
    return (os.environ.get("HYRZ_CARD_SECRET_FILE", "").strip()
            or os.path.join(BASE_DIR, "config", "cardlink.secret"))


def _link_secret():
    s = os.environ.get("HYRZ_CARD_LINK_SECRET", "").strip()
    if not s:
        try:
            with open(secret_file(), "r") as f:
                s = f.read().strip()
        except IOError:
            s = ""
    if s:
        return s.encode("utf-8")
    # 没配就从 Fernet 密钥派生（环境变量或密钥文件均可），保证重启后签名仍可验证。
    # 不能退化为硬编码常量，否则任何人都能伪造卡密扫码链接。
    try:
        key = crypto_util.get_key(KEY_PATH)
        return hashlib.sha256(b"card-link:" + key).digest()
    except Exception as e:
        raise RuntimeError("缺少卡密链接签名密钥：请配置 HYRZ_CARD_LINK_SECRET 或 FERNET_KEY") from e


def make_link(ttl_days=30):
    """生成带签名的扫码链接参数：<ts_base36>.<hmac16>。"""
    ts = int(time.time()) + int(ttl_days) * 86400
    payload = format(ts, "x")
    sig = hmac.new(_link_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
    return payload + "." + sig


def verify_link(s):
    """校验链接签名；返回 (ok, msg)。"""
    s = (s or "").strip()
    if not s or "." not in s:
        return False, "链接缺少签名参数"
    payload, sig = s.rsplit(".", 1)
    expect = hmac.new(_link_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
    if not hmac.compare_digest(sig, expect):
        return False, "链接签名无效（可能被篡改）"
    try:
        ts = int(payload, 16)
    except ValueError:
        return False, "链接参数无效"
    if ts < int(time.time()):
        return False, "链接已过期，请向卖家索取新链接"
    return True, ""


# ---------------------------------------------------------------- 生成

def batch_create(count=10, plan_days=30, note="", channel="", valid_days=0, ip=""):
    count = max(1, min(int(count or 1), 500))
    plan_days = max(1, min(int(plan_days or 30), 3650))
    valid_days = max(0, min(int(valid_days or 0), 3650))
    batch_id = datetime.now().strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(2)
    now = _now()
    expires_at = _ts_after(valid_days) if valid_days > 0 else ""
    conn = db.get_conn()
    codes = []
    for _ in range(count):
        for _try in range(8):
            code = gen_code()
            h = code_hash(code)
            if conn.execute("SELECT 1 FROM cards WHERE code_hash=?", (h,)).fetchone():
                continue
            conn.execute(
                "INSERT INTO cards(code_hash, code_enc, code_mask, plan_days, note, channel,"
                " status, valid_days, batch_id, created_at, expires_at)"
                " VALUES(?,?,?,?,?,?,'unused',?,?,?,?)",
                (h, _enc(code), mask_code(code), plan_days, note or "", channel or "",
                 valid_days, batch_id, now, expires_at))
            codes.append(code)
            break
    conn.commit()
    conn.close()
    _audit("生成卡密", None, "", "批量生成 %d 张，套餐 %d 天，批次 %s" % (len(codes), plan_days, batch_id), ip)
    return {"batch": batch_id, "count": len(codes), "codes": codes,
            "plan_days": plan_days, "valid_days": valid_days}


# ---------------------------------------------------------------- 限流

def lock_remaining(ip):
    conn = db.get_conn()
    row = conn.execute("SELECT locked_until FROM card_fail WHERE ip=?", (ip or "",)).fetchone()
    conn.close()
    if not row:
        return 0
    left = float(row["locked_until"] or 0) - time.time()
    return int(left) if left > 0 else 0


def _fail(ip):
    now = time.time()
    conn = db.get_conn()
    row = conn.execute("SELECT fails, locked_until FROM card_fail WHERE ip=?", (ip or "",)).fetchone()
    fails = (int(row["fails"]) + 1) if row else 1
    locked = 0.0
    if fails >= MAX_FAIL:
        locked = now + LOCK_SECONDS
        fails = 0
    if row:
        conn.execute("UPDATE card_fail SET fails=?, locked_until=?, updated_at=? WHERE ip=?",
                     (fails, locked, _now(), ip or ""))
    else:
        conn.execute("INSERT INTO card_fail(ip, fails, locked_until, updated_at) VALUES(?,?,?,?)",
                     (ip or "", fails, locked, _now()))
    conn.commit()
    conn.close()
    return MAX_FAIL - fails if not locked else 0


def clear_fail(ip):
    conn = db.get_conn()
    conn.execute("DELETE FROM card_fail WHERE ip=?", (ip or "",))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- 查询

def _row_to_dict(r):
    d = dict(r)
    d["status_text"] = STATUS_TEXT.get(d.get("status"), d.get("status"))
    d.pop("code_enc", None)
    d.pop("code_hash", None)
    return d


def _effective_status(d):
    """未使用但已过卡密有效期的，显示/统计为已过期。"""
    if d.get("status") == "unused" and d.get("expires_at"):
        exp = _parse(d["expires_at"])
        if exp and exp < datetime.now():
            return "expired"
    return d.get("status") or "unused"


def get(card_id):
    conn = db.get_conn()
    r = conn.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
    conn.close()
    if not r:
        return None
    d = _row_to_dict(r)
    d["status"] = _effective_status(d)
    return d


def get_raw_by_code(code):
    conn = db.get_conn()
    r = conn.execute("SELECT * FROM cards WHERE code_hash=?", (code_hash(code),)).fetchone()
    conn.close()
    return dict(r) if r else None


def get_by_ticket(ticket):
    if not ticket:
        return None
    conn = db.get_conn()
    r = conn.execute("SELECT * FROM cards WHERE ticket=?", (ticket,)).fetchone()
    conn.close()
    if not r:
        return None
    d = _row_to_dict(r)
    d["status"] = _effective_status(d)
    return d


def list_cards(status=None, keyword=None, page=1, page_size=20):
    where, args = [], []
    if keyword:
        kw = "%" + keyword.strip() + "%"
        where.append("(code_mask LIKE ? OR note LIKE ? OR channel LIKE ?"
                     " OR bound_role_name LIKE ? OR batch_id LIKE ?)")
        args += [kw, kw, kw, kw, kw]
    sql = "SELECT * FROM cards"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC"
    conn = db.get_conn()
    rows = [_row_to_dict(r) for r in conn.execute(sql, args).fetchall()]
    conn.close()
    for d in rows:
        d["status"] = _effective_status(d)
    if status:
        rows = [d for d in rows if d["status"] == status]
    total = len(rows)
    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or 20), 200))
    start = (page - 1) * page_size
    return rows[start:start + page_size], total


def stats():
    conn = db.get_conn()
    rows = [_row_to_dict(r) for r in conn.execute("SELECT * FROM cards").fetchall()]
    conn.close()
    cnt = {k: 0 for k in STATUS_TEXT}
    for d in rows:
        cnt[_effective_status(d)] = cnt.get(_effective_status(d), 0) + 1
    total = len(rows)
    return {"total": total, "unused": cnt.get("unused", 0), "active": cnt.get("active", 0),
            "bound": cnt.get("bound", 0), "expired": cnt.get("expired", 0),
            "disabled": cnt.get("disabled", 0)}


def export_codes(status="unused", ip=""):
    """导出指定状态的卡密明文（未使用/已过期等），用于发货。留痕。"""
    conn = db.get_conn()
    rows = conn.execute("SELECT * FROM cards ORDER BY id ASC").fetchall()
    conn.close()
    out = []
    for r in rows:
        d = _row_to_dict(r)
        st = _effective_status(d)
        if status and st != status:
            continue
        plain = _dec(r["code_enc"])
        out.append({"id": d["id"], "code": plain or "", "mask": d["code_mask"],
                    "plan_days": d["plan_days"], "status": st,
                    "note": d["note"], "channel": d["channel"],
                    "created_at": d["created_at"], "expires_at": d["expires_at"],
                    "batch_id": d["batch_id"]})
    _audit("导出卡密", None, "", "导出状态=%s 共 %d 张" % (status or "全部", len(out)), ip)
    return out


# ---------------------------------------------------------------- 状态变更

def disable(card_id, ip=""):
    conn = db.get_conn()
    r = conn.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
    if not r:
        conn.close()
        return False, "卡密不存在"
    if r["status"] == "bound":
        conn.close()
        return False, "已绑定的卡密不能禁用（可在账号里停用服务）"
    conn.execute("UPDATE cards SET status='disabled' WHERE id=?", (int(card_id),))
    conn.commit()
    conn.close()
    _audit("禁用卡密", int(card_id), r["code_mask"], "禁用", ip)
    return True, ""


def enable(card_id, ip=""):
    conn = db.get_conn()
    r = conn.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
    if not r:
        conn.close()
        return False, "卡密不存在"
    if r["status"] not in ("disabled",):
        conn.close()
        return False, "只有已禁用的卡密可以恢复"
    conn.execute("UPDATE cards SET status='unused' WHERE id=?", (int(card_id),))
    conn.commit()
    conn.close()
    _audit("恢复卡密", int(card_id), r["code_mask"], "恢复为未使用", ip)
    return True, ""


def unbind(card_id, ip=""):
    conn = db.get_conn()
    r = conn.execute("SELECT * FROM cards WHERE id=?", (int(card_id),)).fetchone()
    if not r:
        conn.close()
        return False, "卡密不存在"
    conn.execute(
        "UPDATE cards SET status='unused', bound_at='', bound_account_id=NULL,"
        " bound_openid_hash='', bound_role_id='', bound_role_name='', service_until='',"
        " ticket='' WHERE id=?", (int(card_id),))
    conn.commit()
    conn.close()
    _audit("解绑卡密", int(card_id), r["code_mask"], "解绑并恢复未使用", ip)
    return True, ""


def invalidate_session(card_id, ip=""):
    """同卡新会话进入时，让旧会话作废（清空 ticket）。"""
    conn = db.get_conn()
    conn.execute("UPDATE cards SET ticket='' WHERE id=?", (int(card_id),))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- 校验与绑定

def verify(code, ip=""):
    """校验卡密。成功返回 (True, payload)，失败 (False, 错误文案)。"""
    left = lock_remaining(ip)
    if left > 0:
        return False, "尝试过于频繁，请 %d 分钟后再试" % max(1, left // 60 + 1)
    norm = normalize(code)
    if len(norm) < 8:
        _fail(ip)
        return False, "卡密格式不正确"
    raw = get_raw_by_code(code)
    if not raw:
        _fail(ip)
        return False, "卡密不存在"
    d = _row_to_dict(raw)
    st = _effective_status(d)
    if st == "bound":
        _fail(ip)
        return False, "卡密已使用"
    if st == "disabled":
        _fail(ip)
        return False, "卡密已被禁用"
    if st == "expired":
        _fail(ip)
        return False, "卡密已过期"
    clear_fail(ip)
    ticket = secrets.token_urlsafe(24)
    conn = db.get_conn()
    conn.execute("UPDATE cards SET ticket=?, last_verify_at=?, verify_count=verify_count+1,"
                 " status=CASE WHEN status='unused' THEN 'active' ELSE status END WHERE id=?",
                 (ticket, _now(), int(raw["id"])))
    conn.commit()
    conn.close()
    _audit("验证卡密", int(raw["id"]), raw["code_mask"], "验证通过", ip)
    return True, {
        "ticket": ticket,
        "card_id": int(raw["id"]),
        "mask": raw["code_mask"],
        "plan_days": int(raw["plan_days"] or 30),
        "note": raw["note"],
        "channel": raw["channel"],
        "expires_at": raw["expires_at"],
    }


def bind(ticket, account_id, openid_hash="", role_id="", role_name="", ip=""):
    """绑定账号：卡密立即失效，计算服务到期时间。返回 (ok, card_dict|err)。"""
    if not ticket:
        return False, "缺少卡密凭证"
    d = get_by_ticket(ticket)
    if not d:
        return False, "卡密凭证无效，请重新输入卡密"
    if d["status"] == "bound":
        return False, "卡密已使用"
    if d["status"] in ("disabled", "expired"):
        return False, "卡密已失效"
    until = _ts_after(int(d["plan_days"] or 30))
    conn = db.get_conn()
    conn.execute(
        "UPDATE cards SET status='bound', bound_at=?, bound_account_id=?, bound_openid_hash=?,"
        " bound_role_id=?, bound_role_name=?, service_until=?, ticket='' WHERE id=?",
        (_now(), int(account_id), openid_hash or "", str(role_id or ""), role_name or "",
         until, int(d["id"])))
    conn.commit()
    conn.close()
    d2 = get(d["id"]) or d
    d2["service_until"] = until
    _audit("绑定卡密", d["id"], d["code_mask"],
           "绑定账号 id=%s 角色=%s 服务至 %s" % (account_id, role_name or role_id, until), ip)
    return True, d2


def find_by_account(account_id):
    conn = db.get_conn()
    r = conn.execute("SELECT * FROM cards WHERE bound_account_id=?", (int(account_id),)).fetchone()
    conn.close()
    if not r:
        return None
    d = _row_to_dict(r)
    d["status"] = _effective_status(d)
    return d


# ---------------------------------------------------------------- 审计

def _audit(action, card_id, mask, detail, ip=""):
    try:
        conn = db.get_conn()
        conn.execute("INSERT INTO card_audit(action, card_id, card_mask, detail, ip, created_at)"
                     " VALUES(?,?,?,?,?,?)",
                     (action, card_id, mask or "", detail or "", ip or "", _now()))
        conn.commit()
        conn.close()
    except Exception:
        pass
    try:
        db.audit("卡密·" + action, mask or "", detail or "", ip or "")
    except Exception:
        pass


def list_audit(limit=200, offset=0, action=None):
    conn = db.get_conn()
    if action:
        rows = conn.execute("SELECT * FROM card_audit WHERE action=? ORDER BY id DESC LIMIT ? OFFSET ?",
                            (action, int(limit), int(offset))).fetchall()
    else:
        rows = conn.execute("SELECT * FROM card_audit ORDER BY id DESC LIMIT ? OFFSET ?",
                            (int(limit), int(offset))).fetchall()
    conn.close()
    return [dict(r) for r in rows]


if __name__ == "__main__":
    init()
    print("cards init ok")
    r = batch_create(3, 30, "测试", "test")
    print(r["codes"])
    ok, p = verify(r["codes"][0], "127.0.0.1")
    print("verify", ok, p)
    print("stats", stats())
    print("link", make_link(30), verify_link(make_link(30)))
