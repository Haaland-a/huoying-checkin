# -*- coding: utf-8 -*-
"""账号级加密代理池：固定绑定、健康状态、跨线程并发租约与强制代理传输。

契约：
- 账号网络请求必须处于 ``with lease(account_id):`` 内；会话只能由
  ``proxies_for_request(account_id)`` 取得代理映射。无绑定、停用、不健康、无容量都抛异常，
  调用链不得省略 proxies 退回直连。
- 代理密码与凭证一样使用 Fernet 加密落库，任何返回值/异常/日志不含密码或带认证的代理 URL。
- 租约落 SQLite（进程内线程与多 worker 共享），过期自动回收；同账号仍由 task_center 串行锁保护。
"""
import contextvars
import sqlite3
import threading
import time
import uuid
from urllib.parse import quote

import requests

import config_store
import crypto_util
import db


class ProxyError(RuntimeError):
    pass


class ProxyRequiredError(ProxyError):
    pass


class ProxyUnavailableError(ProxyError):
    pass


class ProxyLeaseError(ProxyError):
    pass


class ProxyTransportError(ProxyError):
    """出站请求在传输层失败；只携带异常类别，不携带 URL/请求头/凭据。"""


def safe_exc(e):
    """日志安全的异常摘要：仅异常类型，避免 requests 异常中的 URL/查询串落日志。"""
    return type(e).__name__


_LEASES = contextvars.ContextVar("hyrz_proxy_leases", default=())
_schema_lock = threading.Lock()
_health_stop = threading.Event()
_health_thread = None
_health_enabled = True


def _now():
    return db._now()


def _ensure_proxy_schema():
    """旧库就地补 config_version，供健康探针/租约做配置代际校验。

    db.py 保持独立；新库同样会在首次访问本模块时补列（默认 1）。只加列，不改既有数据。
    """
    conn = db.get_conn()
    try:
        with _schema_lock:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(proxies)").fetchall()}
            if cols and "config_version" not in cols:
                try:
                    conn.execute(
                        "ALTER TABLE proxies ADD COLUMN config_version INTEGER NOT NULL DEFAULT 1")
                    conn.commit()
                except sqlite3.OperationalError as e:
                    # 另一进程可能已抢先迁移；仅吞掉“列已存在”，其他锁/IO 错误照常上抛。
                    if "duplicate column" not in str(e).lower():
                        raise
                    try:
                        conn.rollback()
                    except Exception:
                        pass
    finally:
        conn.close()


def _cfg():
    p = config_store.load().get("proxy_pool") or {}
    health_url = str(p.get("health_url") or "https://api.weixin.qq.com/").strip()
    if not health_url.lower().startswith(("http://", "https://")):
        health_url = "https://api.weixin.qq.com/"
    return {
        "ttl": max(1, int(p.get("lease_ttl_seconds", 300))),
        "wait": max(0, int(p.get("lease_wait_seconds", 30))),
        "health_timeout": max(1, int(p.get("health_timeout", 10))),
        "health_url": health_url,
        "failure_threshold": max(1, int(p.get("failure_threshold", 3))),
        "health_interval_minutes": max(1, int(p.get("health_interval_minutes", 15))),
    }


def _validate_port(v):
    try:
        p = int(v)
    except (TypeError, ValueError):
        raise ValueError("端口必须是 1-65535 的整数")
    if not 1 <= p <= 65535:
        raise ValueError("端口必须是 1-65535 的整数")
    return p


def _validate_scheme(v):
    v = str(v or "http").lower().strip()
    if v not in ("http", "https", "socks5", "socks5h"):
        raise ValueError("代理协议仅支持 http/https/socks5/socks5h")
    return v


def _normalize(data, current=None):
    cur = current or {}
    host = str(data.get("host", cur.get("host", "")) or "").strip()
    if not host or any(c in host for c in "/\\@ \t\r\n?#"):
        raise ValueError("代理主机不能为空，且只能是 hostname/IP（不含协议、路径、@）")
    scheme = _validate_scheme(data.get("scheme", cur.get("scheme", "http")))
    port = _validate_port(data.get("port", cur.get("port", 0)))
    username = str(data.get("username", cur.get("username", "")) or "").strip()[:200]
    password = None if data.get("password", cur.get("password")) is None else str(data.get("password", cur.get("password")))[:500]
    if password and not username:
        raise ValueError("填写代理密码时必须同时填写用户名")
    return {
        "name": str(data.get("name", cur.get("name", "")) or "").strip()[:80] or host,
        "scheme": scheme,
        "host": host[:255],
        "port": port,
        "username": username,
        "password": password,
        "enabled": bool(int(data.get("enabled", cur.get("enabled", 1)))),
        "max_concurrency": max(1, min(64, int(data.get("max_concurrency", cur.get("max_concurrency", 1))))),
    }


def create_proxy(data):
    _ensure_proxy_schema()
    n = _normalize(data)
    enc = crypto_util.encrypt_str(n["password"] or "", db.KEY_PATH) if n["password"] else ""
    now = _now()
    conn = db.get_conn()
    try:
        cur = conn.execute(
            """INSERT INTO proxies(name,scheme,host,port,username,password_enc,enabled,max_concurrency,
               status,latency_ms,last_checked_at,last_ok_at,fail_count,config_version,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,'unknown',NULL,'',NULL,0,1,?,?)""",
            (n["name"], n["scheme"], n["host"], n["port"], n["username"], enc,
             int(n["enabled"]), n["max_concurrency"], now, now))
        conn.commit()
        pid = cur.lastrowid
    finally:
        conn.close()
    db.audit("proxy_create", str(pid), "新增代理 %s:%s scheme=%s" % (n["host"], n["port"], n["scheme"]))
    return get_proxy(pid)


def _private_password(enc):
    if not enc:
        return ""
    try:
        return crypto_util.decrypt_str(enc, db.KEY_PATH)
    except Exception:
        return ""


def _row(row, with_secret=False):
    d = dict(row)
    enc = d.pop("password_enc", "")
    d["has_password"] = bool(enc)
    d["enabled"] = bool(d.get("enabled"))
    d["active_leases"] = int(d.pop("active_leases", 0) or 0)
    if with_secret:
        d["password"] = _private_password(enc)
    return d


def _public_one(row):
    # API 永不返回密码、用户名或带真实凭据的 URL；也不为展示而解密密码。
    # 编辑代理时用户名留空表示保留原值，输入新值才替换。
    d = _row(row, with_secret=False)
    d["has_username"] = bool(d.get("username"))
    d.pop("username", None)
    d["proxy_url"] = ""
    d["endpoint"] = "%s://%s:%s" % (d["scheme"], d["host"], d["port"])
    return d


def list_proxies(include_disabled=True):
    _ensure_proxy_schema()
    nowt = time.time()
    conn = db.get_conn()
    try:
        rows = conn.execute(
            """SELECT p.*, (SELECT COUNT(*) FROM proxy_leases l WHERE l.proxy_id=p.id AND l.expires_at>?)
               AS active_leases FROM proxies p ORDER BY p.id""", (nowt,)).fetchall()
    finally:
        conn.close()
    return [_public_one(r) for r in rows if include_disabled or r["enabled"]]


def get_proxy(proxy_id, with_secret=False):
    _ensure_proxy_schema()
    conn = db.get_conn()
    try:
        r = conn.execute("SELECT * FROM proxies WHERE id=?", (int(proxy_id),)).fetchone()
    finally:
        conn.close()
    if not r:
        return None
    return _row(r, with_secret=True) if with_secret else _public_one(r)


def update_proxy(proxy_id, data):
    _ensure_proxy_schema()
    d = dict(data or {})
    # NEVER allow masked placeholder to overwrite the saved password.
    if d.get("password") in ("••••••", "******"):
        d.pop("password", None)
    password_present = "password" in d
    pid = int(proxy_id)
    changed = False
    conn = db.get_conn()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM proxies WHERE id=?", (pid,)).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            return None
        cur = _row(row, with_secret=True)
        n = _normalize(d, cur)
        old_enabled = bool(cur.get("enabled"))
        material_changed = any(str(n.get(k) or "") != str(cur.get(k) or "")
                               for k in ("scheme", "host", "port", "username"))
        if password_present:
            password = n["password"]
            material_changed = material_changed or ((password or "") != (cur.get("password") or ""))
            enc = crypto_util.encrypt_str(password, db.KEY_PATH) if password else ""
        else:
            enc = row["password_enc"]
        reset_health = material_changed or (not old_enabled and n["enabled"])
        # 出口/认证/启停变化推进配置代际：在途健康探针与旧租约均立即失效。
        invalidate = reset_health or (old_enabled and not n["enabled"])
        if reset_health:
            conn.execute(
                """UPDATE proxies SET name=?,scheme=?,host=?,port=?,username=?,password_enc=?,enabled=?,
                   max_concurrency=?,status='unknown',latency_ms=NULL,last_checked_at='',last_ok_at=NULL,
                   fail_count=0,config_version=config_version+1,updated_at=? WHERE id=?""",
                (n["name"], n["scheme"], n["host"], n["port"], n["username"], enc,
                 int(n["enabled"]), n["max_concurrency"], _now(), pid))
        else:
            conn.execute(
                """UPDATE proxies SET name=?,scheme=?,host=?,port=?,username=?,password_enc=?,enabled=?,
                   max_concurrency=?,config_version=config_version+?,updated_at=? WHERE id=?""",
                (n["name"], n["scheme"], n["host"], n["port"], n["username"], enc,
                 int(n["enabled"]), n["max_concurrency"], 1 if invalidate else 0, _now(), pid))
        # 改绑出口、密码或停用后，旧租约立即作废，不能继续使用旧通道。
        if reset_health or not n["enabled"]:
            conn.execute("DELETE FROM proxy_leases WHERE proxy_id=?", (pid,))
        conn.commit()
        changed = True
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
    if changed:
        db.audit("proxy_update", str(proxy_id), "更新代理 %s:%s" % (n["host"], n["port"]))
    return get_proxy(pid)


def delete_proxy(proxy_id):
    pid = int(proxy_id)
    conn = db.get_conn()
    conn.isolation_level = None
    ok = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        refs = conn.execute("SELECT COUNT(*) FROM accounts WHERE proxy_id=? AND proxy_id!=0", (pid,)).fetchone()[0]
        if refs:
            conn.execute("ROLLBACK")
            raise ValueError("仍有 %d 个账号绑定该代理，请先改绑或解绑" % refs)
        cur = conn.execute("DELETE FROM proxies WHERE id=?", (pid,))
        conn.execute("DELETE FROM proxy_leases WHERE proxy_id=?", (pid,))
        conn.commit()
        ok = cur.rowcount > 0
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
    if ok:
        db.audit("proxy_delete", str(proxy_id), "删除代理")
    return ok


def _url(proxy, with_auth=False):
    auth = ""
    if with_auth and proxy.get("username"):
        auth = quote(str(proxy["username"]), safe="") + ":" + quote(str(proxy.get("password") or ""), safe="") + "@"
    host = str(proxy["host"])
    if ":" in host and not host.startswith("["):
        host = "[%s]" % host
    return "%s://%s%s:%s" % (proxy["scheme"], auth, host, proxy["port"])


def _auth_url_for_requests(proxy):
    # requests accepts scheme://user:pass@host:port and strips creds from its own exception text in normal operation.
    return _url(proxy, with_auth=True)


def health_check(proxy_id, timeout=None, url=None):
    """只通过被测代理发起一次无业务状态的 HTTPS 探活，绝不回退直连。"""
    _ensure_proxy_schema()
    p = get_proxy(proxy_id, with_secret=True)
    if not p:
        return {"ok": False, "error": "代理不存在"}
    version = int(p.get("config_version") or 1)
    if not p.get("enabled"):
        return {"ok": False, "latency_ms": None, "error": "代理已停用"}
    c = _cfg()
    if p["scheme"] in ("socks5", "socks5h"):
        try:
            import socks  # noqa: F401
        except Exception:
            res = {"ok": False, "latency_ms": None, "error": "缺少 PySocks，无法使用 SOCKS5 代理"}
            return _record_health(proxy_id, res, config_version=version)
    proxy_url = _auth_url_for_requests(p)
    s = requests.Session()
    s.trust_env = False
    t0 = time.perf_counter()
    try:
        r = s.get(url or c["health_url"], proxies={"http": proxy_url, "https": proxy_url},
                  timeout=timeout or c["health_timeout"], allow_redirects=False, stream=True)
        try:
            ms = int((time.perf_counter() - t0) * 1000)
            ok = r.status_code in (200, 204, 301, 302, 400, 401, 403, 404)
            res = {"ok": ok, "latency_ms": ms, "error": "" if ok else "HTTP %s" % r.status_code}
        finally:
            close = getattr(r, "close", None)
            if close:
                close()
    except Exception as e:
        res = {"ok": False, "latency_ms": int((time.perf_counter() - t0) * 1000),
               "error": "代理请求失败：%s" % type(e).__name__}
    finally:
        s.close()
    return _record_health(proxy_id, res, config_version=version)


def _record_health(proxy_id, res, config_version=None):
    """原子累计失败次数；探针若跨越改密/改址/启停，则只返回 stale，不覆盖新状态。"""
    _ensure_proxy_schema()
    pid = int(proxy_id)
    now = _now()
    threshold = _cfg()["failure_threshold"]
    conn = db.get_conn()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT fail_count,config_version,enabled FROM proxies WHERE id=?", (pid,)).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            return res
        expected = int(row["config_version"] or 1) if config_version is None else int(config_version)
        stale = (int(row["config_version"] or 1) != expected) or not bool(row["enabled"])
        if res["ok"]:
            cur = conn.execute("""UPDATE proxies SET status='healthy',latency_ms=?,last_checked_at=?,
                          last_ok_at=?,fail_count=0,updated_at=?
                          WHERE id=? AND enabled=1 AND config_version=?""",
                         (res.get("latency_ms"), now, now, now, pid, expected))
            stale = stale or cur.rowcount != 1
            if not stale:
                res["status"] = "healthy"
                res["fail_count"] = 0
        else:
            cur = conn.execute("""UPDATE proxies SET
                          fail_count=COALESCE(fail_count,0)+1,
                          status=CASE WHEN COALESCE(fail_count,0)+1>=? THEN 'unhealthy' ELSE 'degraded' END,
                          latency_ms=?,last_checked_at=?,updated_at=?
                          WHERE id=? AND enabled=1 AND config_version=?""",
                         (threshold, res.get("latency_ms"), now, now, pid, expected))
            stale = stale or cur.rowcount != 1
            if not stale:
                got = conn.execute("SELECT status,fail_count FROM proxies WHERE id=?", (pid,)).fetchone()
                res["status"] = got["status"]
                res["fail_count"] = int(got["fail_count"] or 0)
        if stale:
            conn.execute("ROLLBACK")
            res = dict(res)
            res["stale"] = True
            res.pop("status", None)
            res.pop("fail_count", None)
        else:
            conn.commit()
        return res
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def health_check_all():
    out = []
    for p in list_proxies():
        if not p["enabled"]:
            continue
        r = health_check(p["id"])
        out.append({"id": p["id"], "name": p["name"], **r})
    return out


def set_account_proxy(account_id, proxy_id):
    """显式固定绑定/解绑（proxy_id=0）；验证代理存在并启用。"""
    account_id = int(account_id)
    proxy_id = int(proxy_id or 0)
    conn = db.get_conn()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        a = conn.execute("SELECT id FROM accounts WHERE id=?", (account_id,)).fetchone()
        if not a:
            conn.execute("ROLLBACK")
            raise LookupError("账号不存在")
        if proxy_id:
            # 绑定与启停检查处于同一写事务，不能把刚被停用/删除的代理写进账号。
            p = conn.execute("SELECT id,enabled FROM proxies WHERE id=?", (proxy_id,)).fetchone()
            if not p:
                conn.execute("ROLLBACK")
                raise LookupError("代理不存在")
            if not p["enabled"]:
                conn.execute("ROLLBACK")
                raise ValueError("代理已停用，不能绑定")
        conn.execute("UPDATE accounts SET proxy_id=?,updated_at=? WHERE id=?", (proxy_id, _now(), account_id))
        # 旧绑定租约必须立即作废，避免改绑后仍借旧代理并发执行。
        conn.execute("DELETE FROM proxy_leases WHERE account_id=?", (account_id,))
        conn.commit()
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
    db.audit("account_proxy_bind", "%s->%s" % (account_id, proxy_id), "账号绑定代理")
    return True


def account_proxy_map():
    conn = db.get_conn()
    try:
        rows = conn.execute("SELECT id, remark, proxy_id FROM accounts ORDER BY id").fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def _acquire_once(account_id, ttl, proxy_id=None, temporary=False):
    """原子检查容量并写入租约；返回 proxy 行或 None（容量满）。"""
    _ensure_proxy_schema()
    conn = db.get_conn()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        # 在拿到写锁之后取时钟，避免排队期间把租约写成“出生即过期”。
        nowt = time.time()
        conn.execute("DELETE FROM proxy_leases WHERE expires_at<=?", (nowt,))
        if temporary:
            candidates = conn.execute(
                """SELECT p.* FROM proxies p WHERE p.enabled=1 AND p.status!='unhealthy'
                   AND (?=0 OR p.id=?)
                   AND (SELECT COUNT(*) FROM proxy_leases l WHERE l.proxy_id=p.id AND l.expires_at>?) < p.max_concurrency
                   ORDER BY p.id""", (int(proxy_id or 0), int(proxy_id or 0), nowt)).fetchall()
            if not candidates:
                conn.execute("ROLLBACK")
                return None
            p = candidates[0]
        else:
            a = conn.execute("SELECT proxy_id,enabled FROM accounts WHERE id=?", (int(account_id),)).fetchone()
            if not a or not int(a["proxy_id"] or 0):
                conn.execute("ROLLBACK")
                raise ProxyRequiredError("账号未绑定代理，已拒绝执行（禁止静默直连）")
            if not bool(a["enabled"]):
                conn.execute("ROLLBACK")
                raise ProxyUnavailableError("账号已停用，已拒绝执行")
            p = conn.execute("SELECT * FROM proxies WHERE id=?", (int(a["proxy_id"]),)).fetchone()
        if not p:
            conn.execute("ROLLBACK")
            raise ProxyRequiredError("账号绑定的代理不存在，已拒绝执行")
        if not p["enabled"]:
            conn.execute("ROLLBACK")
            raise ProxyUnavailableError("绑定的代理已停用")
        if p["status"] == "unhealthy":
            conn.execute("ROLLBACK")
            raise ProxyUnavailableError("绑定的代理健康检查失败，已停止调度")
        active = conn.execute("SELECT COUNT(*) FROM proxy_leases WHERE proxy_id=? AND expires_at>?", (p["id"], nowt)).fetchone()[0]
        if int(active) >= int(p["max_concurrency"] or 1):
            conn.execute("ROLLBACK")
            return None
        lid = uuid.uuid4().hex
        conn.execute("INSERT INTO proxy_leases(lease_id,proxy_id,account_id,acquired_at,expires_at) VALUES(?,?,?,?,?)",
                     (lid, p["id"], 0 if temporary else int(account_id), nowt, nowt + ttl))
        conn.execute("COMMIT")
        # 租约对象只需 id/config_version；明文代理密码只在单次出站映射中短暂存在。
        return _row(p, with_secret=False), lid
    except ProxyError:
        raise
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


class Lease:
    def __init__(self, account_id, ttl=None, wait=None, proxy_id=None, temporary=False):
        self.account_id = int(account_id)
        self.owner_id = 0 if temporary else int(account_id)
        self.temporary = temporary
        self.proxy_id = proxy_id
        self.ttl = ttl
        self.wait = wait
        self.proxy = None
        self.lease_id = ""
        self.ttl_seconds = None
        self._token = None

    def __enter__(self):
        c = _cfg()
        ttl = max(1, int(self.ttl if self.ttl is not None else c["ttl"]))
        self.ttl_seconds = ttl
        deadline = time.time() + (c["wait"] if self.wait is None else max(0, int(self.wait)))
        last_err = None
        while True:
            try:
                got = _acquire_once(self.account_id, ttl, proxy_id=self.proxy_id, temporary=self.temporary)
                if got:
                    self.proxy, self.lease_id = got
                    cfgv = int(self.proxy.get("config_version") or 1)
                    self._token = _LEASES.set(tuple(_LEASES.get()) + (
                        (self.owner_id, self.proxy["id"], self.lease_id, ttl, cfgv),))
                    return self
                last_err = ProxyUnavailableError("没有可用的绑定代理或代理并发已满，等待租约超时")
            except ProxyError as e:
                last_err = e
                if isinstance(e, (ProxyRequiredError, ProxyUnavailableError)) and "已满" not in str(e):
                    # Required / disabled / unhealthy are deterministic; don't busy-loop.
                    if "等待租约超时" not in str(e):
                        raise
            if time.time() >= deadline:
                raise last_err or ProxyLeaseError("无法取得代理租约")
            time.sleep(0.1)

    def __exit__(self, exc_type, exc, tb):
        if self._token is not None:
            try:
                _LEASES.reset(self._token)
            except Exception:
                pass
            self._token = None
        if self.lease_id:
            conn = db.get_conn()
            try:
                conn.execute("DELETE FROM proxy_leases WHERE lease_id=? AND account_id=?", (self.lease_id, self.owner_id))
                conn.commit()
            finally:
                conn.close()
        return False


def lease(account_id, ttl=None, wait=None):
    return Lease(account_id, ttl=ttl, wait=wait)


def system_lease(proxy_id=None, ttl=None, wait=None):
    """入库前角色校验等无账号上下文场景：显式租用任一/指定的健康代理，绝不允许直连。"""
    return Lease(0, ttl=ttl, wait=wait, proxy_id=proxy_id, temporary=True)


def active_lease(account_id):
    for entry in reversed(_LEASES.get()):
        aid, pid, lid = entry[:3]
        ttl = entry[3] if len(entry) > 3 else None
        cfgv = entry[4] if len(entry) > 4 else None
        if (account_id is None and int(aid) == 0) or (account_id is not None and int(aid) == int(account_id)):
            return {"account_id": int(aid), "proxy_id": int(pid), "lease_id": lid, "ttl": ttl,
                    "config_version": cfgv}
    return None


class ProxyMapping(dict):
    """可直接交给 requests 的代理映射；repr/str 恒脱敏，deadline 供单请求总时限使用。"""

    def __init__(self, data, *, lease_id, proxy_id, expires_at, deadline_monotonic):
        super().__init__(data)
        self.lease_id = lease_id
        self.proxy_id = proxy_id
        self.expires_at = expires_at
        self.deadline_monotonic = deadline_monotonic

    def __repr__(self):
        return "<ProxyMapping proxy_id=%s lease_id=%s redacted>" % (self.proxy_id, self.lease_id)

    __str__ = __repr__


def proxies_for_request(account_id):
    """严格续租并返回与有效租约一致的同一条代理；凭据仅在内存映射中。

    租约校验、账号当前绑定/启停、代理启停/健康/配置代际及续租写入都在同一 BEGIN IMMEDIATE
    事务里完成。任何一项已变更都立即拒绝，绝不返回已撤销的旧代理 URL。
    """
    lid = active_lease(account_id)
    if not lid:
        raise ProxyRequiredError("请求未持有对应账号的代理租约，已拒绝直连")
    owner = 0 if account_id is None else int(account_id)
    if int(lid["account_id"]) != owner:
        raise ProxyLeaseError("代理租约与账号不匹配")
    _ensure_proxy_schema()
    c = _cfg()
    ttl = max(1, int(lid.get("ttl") or c["ttl"]))
    conn = db.get_conn()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        nowt = time.time()
        mono_anchor = time.monotonic()
        row = conn.execute(
            """SELECT p.*, l.expires_at AS _lease_expires_at, l.account_id AS _lease_owner
               FROM proxy_leases l JOIN proxies p ON p.id=l.proxy_id
               WHERE l.lease_id=? AND l.account_id=? AND l.proxy_id=? AND l.expires_at>?""",
            (lid["lease_id"], owner, int(lid["proxy_id"]), nowt)).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            raise ProxyLeaseError("代理租约已失效，请重试")
        if owner:
            a = conn.execute("SELECT proxy_id,enabled FROM accounts WHERE id=?", (owner,)).fetchone()
            if not a or int(a["proxy_id"] or 0) != int(row["id"]) or not bool(a["enabled"]):
                conn.execute("ROLLBACK")
                raise ProxyLeaseError("账号代理绑定已变更或账号已停用，租约已失效")
        if not bool(row["enabled"]):
            conn.execute("ROLLBACK")
            raise ProxyUnavailableError("代理当前不可用")
        if row["status"] == "unhealthy":
            conn.execute("ROLLBACK")
            raise ProxyUnavailableError("代理当前不可用")
        if lid.get("config_version") is not None and int(row["config_version"] or 1) != int(lid["config_version"]):
            conn.execute("ROLLBACK")
            raise ProxyLeaseError("代理配置已变更，租约已失效")
        new_expires = nowt + ttl
        cur = conn.execute(
            """UPDATE proxy_leases SET expires_at=?
               WHERE lease_id=? AND account_id=? AND proxy_id=? AND expires_at>?""",
            (new_expires, lid["lease_id"], owner, int(row["id"]), nowt))
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            raise ProxyLeaseError("代理租约续租失败，请重试")
        conn.commit()
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
    url = _auth_url_for_requests(_row(row, with_secret=True))
    # 同一代理同时用于 HTTP/HTTPS；显式传递且 Session.trust_env=False，确保 no_proxy 不能使其直连。
    # 响应体读取/重定向也受这个本地单调时钟截止点约束（严格不晚于续租后的租约到期）。
    deadline = mono_anchor + ttl
    return ProxyMapping({"http": url, "https": url}, lease_id=lid["lease_id"],
                        proxy_id=int(row["id"]), expires_at=new_expires,
                        deadline_monotonic=deadline)


def proxy_info_for_lease(account_id):
    lid = active_lease(account_id)
    if not lid:
        return None
    p = get_proxy(lid["proxy_id"])
    return {"id": p["id"], "name": p["name"], "host": p["host"], "port": p["port"], "scheme": p["scheme"]} if p else None


def status_summary():
    ps = list_proxies()
    counts = {}
    for p in ps:
        counts[p["status"]] = counts.get(p["status"], 0) + 1
    conn = db.get_conn()
    try:
        bound = conn.execute("SELECT COUNT(*) FROM accounts WHERE proxy_id!=0 AND proxy_id IS NOT NULL").fetchone()[0]
        total = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        nowt = time.time()
        leases = [dict(r) for r in conn.execute("SELECT lease_id,proxy_id,account_id,expires_at FROM proxy_leases WHERE expires_at>?", (nowt,)).fetchall()]
    finally:
        conn.close()
    return {"counts": counts, "total": len(ps), "bound_accounts": bound, "total_accounts": total,
            "active_leases": leases, "proxies": ps}


def cleanup_expired():
    conn = db.get_conn()
    try:
        cur = conn.execute("DELETE FROM proxy_leases WHERE expires_at<=?", (time.time(),))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def apply_config(cfg=None):
    global _health_enabled
    cfg = cfg or config_store.load()
    _health_enabled = bool((cfg.get("proxy_pool") or {}).get("health_check_enabled", True))


def health_enabled():
    return bool(_health_enabled)


def _health_loop():
    last = 0.0
    while not _health_stop.wait(5):
        try:
            cleanup_expired()
            if not _health_enabled:
                continue
            interval = _cfg()["health_interval_minutes"] * 60
            if time.time() - last >= interval:
                last = time.time()
                health_check_all()
        except Exception:
            # 探活线程永远不能拖垮 Web 服务；失败已由单代理事务记录。
            continue


def start_health_monitor():
    global _health_thread
    if _health_thread and _health_thread.is_alive():
        return _health_thread
    _health_stop.clear()
    _health_thread = threading.Thread(target=_health_loop, name="proxy-health", daemon=True)
    _health_thread.start()
    return _health_thread


def stop_health_monitor():
    _health_stop.set()
    t = _health_thread
    if t and t.is_alive() and t is not threading.current_thread():
        t.join(timeout=2)
