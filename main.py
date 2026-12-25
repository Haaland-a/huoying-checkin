# -*- coding: utf-8 -*-
"""
火影情报社 · 多账号自动签到系统 —— FastAPI 后端
监听 127.0.0.1:8080（nginx 反代）。除 /api/login、/api/health 外均需登录鉴权。
"""
import csv
import io
import ipaddress
import json
import os
import platform
import re
import sys
import threading
import requests
import time
import urllib.parse
import zipfile
from datetime import datetime, timezone, timedelta

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from fastapi import FastAPI, Request, HTTPException, Depends, Query
from fastapi.responses import JSONResponse, FileResponse, StreamingResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional, List

import db
import auth
import checkin
import runner
import scheduler
import cards
import config_store
import notify
import sysinfo
import task_center
import proxy_pool
from crypto_util import mask

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

CN_TZ = timezone(timedelta(hours=8))


def _nowcn():
    """面板统一按北京时间（服务器系统时区为 UTC）。"""
    return datetime.now(CN_TZ)


def _norm_qq_uin(value) -> str:
    """QQ UIN 只接受纯数字 5~12 位；不把含其它字符的值静默“提取成数字”。"""
    s = str(value or "").strip()
    return s if re.fullmatch(r"\d{5,12}", s) else ""


APP_VERSION = "0.5.0"
STARTED_AT = _nowcn()

app = FastAPI(title="火影情报社签到系统", docs_url=None, redoc_url=None)


# ---------------- 鉴权 ----------------
def _extract_token(request: Request) -> Optional[str]:
    auth_header = request.headers.get("authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:].strip()
    return request.cookies.get("session")


def _client_ip(request: Request) -> str:
    """仅在直连对端是明确配置的反向代理时解析转发链，且从右向左读取。"""
    peer = request.client.host if request.client else ""
    try:
        peer_ip = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    raw = os.environ.get("HYRZ_TRUSTED_PROXIES", "127.0.0.1,::1")
    trusted = []
    for item in raw.split(","):
        try:
            trusted.append(ipaddress.ip_network(item.strip(), strict=False))
        except ValueError:
            continue
    if not any(peer_ip in net for net in trusted):
        return peer
    hops = request.headers.get("x-forwarded-for", "").split(",")
    # 最右一跳由我们的可信代理追加；仅跳过可信跳，首个不可信地址才是来源。
    for hop in reversed(hops):
        try:
            addr = ipaddress.ip_address(hop.strip())
        except ValueError:
            break
        if not any(addr in net for net in trusted):
            return str(addr)
    return peer


def require_auth(request: Request):
    token = _extract_token(request)
    if not token or not auth.valid_session(token):
        raise HTTPException(status_code=401, detail="未登录或会话已过期")
    return token


# ---------------- 请求模型 ----------------
class LoginBody(BaseModel):
    password: str


class ChangePwdBody(BaseModel):
    old_password: str
    new_password: str


class AccountBody(BaseModel):
    remark: str = ""
    platform: str = "qc"
    qq_uin: Optional[str] = None
    area: str = ""
    platId: str = ""
    partition: str = ""
    roleId: str = ""
    roleName: str = ""
    enabled: int = 1
    credential: Optional[dict] = None
    proxy_id: Optional[int] = 0


class AccountUpdateBody(BaseModel):
    """部分更新：未提交的字段保持原值，尤其不能因省略 proxy_id 而静默解绑。"""
    remark: Optional[str] = None
    platform: Optional[str] = None
    qq_uin: Optional[str] = None
    area: Optional[str] = None
    platId: Optional[str] = None
    partition: Optional[str] = None
    roleId: Optional[str] = None
    roleName: Optional[str] = None
    enabled: Optional[int] = None
    credential: Optional[dict] = None
    proxy_id: Optional[int] = None


class ProxyBody(BaseModel):
    name: str = ""
    scheme: str = "http"
    host: str
    port: int
    username: str = ""
    password: Optional[str] = None
    enabled: int = 1
    max_concurrency: int = 1
    clear_password: bool = False
    clear_username: bool = False


class AccountProxyBody(BaseModel):
    proxy_id: int = 0


class ProbeBody(BaseModel):
    openid: str
    access_token: str
    acctype: str = "qc"
    appid: str = checkin.DEFAULT_APPID
    qq_uin: Optional[str] = None


class BatchBody(BaseModel):
    action: str                      # enable/disable/run/delete
    account_ids: List[int] = []


class QueueBody(BaseModel):
    account_ids: List[int] = []
    all_enabled: bool = False
    note: str = ""


class ConfigBody(BaseModel):
    patch: dict = {}
    clear_secrets: List[str] = []


class ConfigRawBody(BaseModel):
    config: dict = {}
    clear_secrets: List[str] = []


class RestoreBody(BaseModel):
    name: Optional[str] = None


class IngestBody(BaseModel):
    openid: str
    access_token: str
    acctype: str = checkin.DEFAULT_ACCTYPE
    appid: str = checkin.DEFAULT_APPID
    remark: str = ""
    ieg_ams_token: str = ""
    ieg_ams_token_time: str = ""
    ieg_ams_token_v2: str = ""
    unionid: str = ""
    refresh_token: str = ""
    card_ticket: str = ""
    link_token: str = ""
    roleId: str = ""
    roleName: str = ""
    area: str = ""
    platId: str = ""
    partition: str = ""
    renew: bool = False
    qq_uin: str = ""
    renew_account_ids: List[int] = []
    force: bool = False


class RenewAlertBody(BaseModel):
    qq_uin: str = ""
    account_ids: List[int] = []
    detail: str = ""
    attempts: int = 0
    # True 只用于已确认的快速登录凭证失效（或该 QQ 已不在快速登录列表）。
    # 普通网络/插件临时失败必须为 False，不能把账号永久置为待扫码。
    rescan_required: bool = False


# ---------------- 登录 ----------------
@app.post("/api/login")
def api_login(body: LoginBody, request: Request):
    ip = _client_ip(request)
    left = db.login_lock_remaining(ip)
    if left > 0:
        raise HTTPException(status_code=429, detail="尝试次数过多，请 %d 秒后再试" % left)
    token = auth.login(body.password)
    if not token:
        fails, lock = db.record_login_fail(
            ip,
            int(config_store.get("security", "max_login_fail", default=5)),
            int(config_store.get("security", "lock_minutes", default=15)))
        db.audit("登录失败", ip, "第 %d 次失败%s" % (fails, "，已锁定" if lock else ""), ip)
        detail = "密码错误" if not lock else "密码错误次数过多，已锁定 %d 分钟" % (lock // 60)
        raise HTTPException(status_code=401, detail=detail)
    db.clear_login_fail(ip)
    db.audit("登录成功", ip, "", ip)
    ttl = int(config_store.get("security", "session_ttl_hours", default=12)) * 3600
    resp = JSONResponse({"ok": True, "token": token, "ttl": ttl})
    resp.set_cookie("session", token, httponly=True, samesite="lax", max_age=ttl)
    return resp


@app.post("/api/logout")
def api_logout(request: Request):
    token = _extract_token(request)
    if token:
        auth.revoke_session(token)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("session")
    return resp


@app.post("/api/change-password")
def api_change_password(body: ChangePwdBody, request: Request, token=Depends(require_auth)):
    ok, msg = auth.change_password(body.old_password, body.new_password, keep_token=token)
    db.audit("修改密码", "admin", msg, _client_ip(request))
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "msg": msg}


@app.get("/api/me")
def api_me(_=Depends(require_auth)):
    return {"ok": True, "role": "admin", "ttl_hours": config_store.get("security", "session_ttl_hours", default=12)}


# ---------------- 健康检查 ----------------
@app.get("/api/health")
def api_health():
    return {"ok": True, "time": _nowcn().strftime("%Y-%m-%d %H:%M:%S"), "version": APP_VERSION}


@app.get("/api/health/deep")
def api_health_deep(_=Depends(require_auth)):
    return sysinfo.health()


# ---------------- 系统状态 ----------------
@app.get("/api/system")
def api_system(_=Depends(require_auth)):
    st = sysinfo.system_status()
    st["app"]["version"] = APP_VERSION
    st["backups"] = sysinfo.list_backups()[:5]
    st["notify"] = notify.channels()
    return st


@app.post("/api/system/backup")
def api_system_backup(_=Depends(require_auth)):
    return {"ok": True, "backup": sysinfo.backup(reason="manual")}


@app.get("/api/system/backups")
def api_system_backups(_=Depends(require_auth)):
    return {"backups": sysinfo.list_backups()}


@app.get("/api/system/backup/{name}")
def api_system_backup_download(name: str, _=Depends(require_auth)):
    p = sysinfo.backup_path(name)
    if not p:
        raise HTTPException(status_code=404, detail="备份不存在")
    return FileResponse(p, filename=name, media_type="application/octet-stream")


@app.post("/api/system/restore")
async def api_system_restore(request: Request, _=Depends(require_auth)):
    """恢复数据库：JSON {name} 用已有备份；原始字节流则作为上传文件导入。"""
    ctype = (request.headers.get("content-type") or "").lower()
    try:
        if "application/json" in ctype:
            data = await request.json()
            res = sysinfo.restore(name=(data or {}).get("name"))
        else:
            raw = await request.body()
            if len(raw) < 4096:
                raise ValueError("上传文件过小，不是有效数据库")
            tmp = sysinfo.new_temp_path()
            with open(tmp, "wb") as f:
                f.write(raw)
            res = sysinfo.restore(upload_path=tmp)
            try:
                os.remove(tmp)
            except Exception:
                pass
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail="恢复失败：%s" % str(e)[:200])
    return {"ok": True, **res}


@app.post("/api/system/logs/cleanup")
def api_system_logs_cleanup(_=Depends(require_auth)):
    return {"ok": True, **sysinfo.cleanup_logs()}


# ---------------- 仪表盘 ----------------
@app.get("/api/dashboard")
def api_dashboard(_=Depends(require_auth)):
    accounts = db.list_accounts()
    today = _nowcn().strftime("%Y-%m-%d")
    enabled = [a for a in accounts if a["enabled"]]
    login_invalid = [a for a in accounts if a["login_invalid"]]
    rescan_required = [a for a in accounts if a.get("renew_rescan_required")]
    stats = db.today_stats()
    series = db.daily_series(30)
    status_map = db.today_status_map()
    rewards_today = 0
    try:
        _, _, by_kind, _ = db.list_rewards(date_from=today, date_to=today, limit=1)
        rewards_today = sum(int(k.get("c") or 0) for k in by_kind)
    except Exception:
        pass
    scan = task_center.scan_state()
    scan_map = {a["account_id"]: a for a in scan["accounts"]}
    # 凭证由续期线程自动续期（QQ 在线静默取码 / 微信 refresh_token），
    # 不再按固定 24h 寿命推算「剩余时间」或临期告警，避免健康账号被误报为已过期。
    acc_rows = []
    for a in accounts:
        s = scan_map.get(a["id"]) or {}
        st = status_map.get(a["id"]) or {}
        age_h = _token_age_hours(a.get("token_issued_at"))
        acc_rows.append({
            "id": a["id"], "remark": a["remark"], "roleName": a["roleName"],
            "platform": a.get("platform") or "",
            "partition": a["partition"], "enabled": a["enabled"],
            "login_invalid": a["login_invalid"],
            "renew_rescan_required": a.get("renew_rescan_required") or 0,
            "renew_rescan_reason": a.get("renew_rescan_reason") or "",
            "renew_rescan_at": a.get("renew_rescan_at") or "",
            "token_issued_at": a.get("token_issued_at") or "",
            "token_age_hours": age_h,
            "last_run_at": a.get("last_run_at"),
            "last_result": a.get("last_result") or "",
            "signed": (True if st.get("signed") else (False if st else None)),
            "integral": (s.get("integral") if s.get("integral") is not None
                         else st.get("integral")),
            "tasks_total": len(s.get("tasks") or []),
            "tasks_done": len([t for t in (s.get("tasks") or []) if t.get("curDone")]),
            "scan_error": s.get("error") or "",
        })
    return {
        "account_count": len(accounts),
        "enabled_count": len(enabled),
        "today_success": db.today_success_count(),
        "today_stats": stats,
        "today_failed": stats.get("fail", 0) + stats.get("login_invalid", 0),
        "rewards_today": rewards_today,
        "login_invalid": [{"id": a["id"], "remark": a["remark"] or a["roleName"],
                           "roleName": a["roleName"], "partition": a["partition"]}
                          for a in login_invalid],
        "rescan_required": [{"id": a["id"], "remark": a["remark"] or a["roleName"],
                             "roleName": a["roleName"], "partition": a["partition"],
                             "qq_uin": a.get("qq_uin") or "",
                             "reason": a.get("renew_rescan_reason") or "",
                             "at": a.get("renew_rescan_at") or ""}
                            for a in rescan_required],
        "expiring": [],
        "next_runs": scheduler.next_run_times(),
        "heatmap": series,
        "trend": series,
        "accounts": acc_rows,
        "scan": {"at": scan["at"], "running": scan["running"]},
        "today": today,
        "config": {"schedule": config_store.get("schedule")},
    }


# ---------------- 账号管理 ----------------
@app.get("/api/accounts")
def api_accounts(enabled: Optional[int] = None, keyword: Optional[str] = None,
                 status: Optional[str] = None, sort: str = "id", order: str = "asc",
                 page: int = 1, page_size: int = 200, _=Depends(require_auth)):
    rows = db.list_accounts(enabled=enabled, keyword=keyword)
    if status == "rescan_required":
        rows = [a for a in rows if a.get("renew_rescan_required")]
    elif status == "login_invalid":
        rows = [a for a in rows if a["login_invalid"]]
    elif status == "ok":
        rows = [a for a in rows if not a["login_invalid"] and not a.get("renew_rescan_required")]
    elif status == "disabled":
        rows = [a for a in rows if not a["enabled"]]
    elif status == "enabled":
        rows = [a for a in rows if a["enabled"]]

    keyfn = {
        "id": lambda a: a["id"],
        "remark": lambda a: (a.get("remark") or ""),
        "roleName": lambda a: (a.get("roleName") or ""),
        "last_run_at": lambda a: (a.get("last_run_at") or ""),
        "created_at": lambda a: (a.get("created_at") or ""),
    }.get(sort, lambda a: a["id"])
    rows.sort(key=keyfn, reverse=(order == "desc"))
    total = len(rows)
    page = max(1, page)
    page_size = max(1, min(500, page_size))
    rows = rows[(page - 1) * page_size: page * page_size]
    status_map = db.today_status_map()
    for a in rows:
        st = status_map.get(a["id"]) or {}
        a["signed"] = True if st.get("signed") else (False if st else None)
        a["today_status"] = st.get("status") or ""
    return {"accounts": rows, "total": total, "page": page, "page_size": page_size}


@app.post("/api/accounts")
def api_account_create(body: AccountBody, request: Request, _=Depends(require_auth)):
    data = body.model_dump()
    if body.qq_uin is not None:
        raw_uin = str(body.qq_uin).strip()
        if raw_uin:
            data["qq_uin"] = _norm_qq_uin(raw_uin)
            if not data["qq_uin"]:
                raise HTTPException(status_code=400, detail="qq_uin 必须是纯数字 QQ 号")
        else:
            data["qq_uin"] = ""
    try:
        aid = db.create_account(data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.audit("创建账号", str(aid), body.remark, _client_ip(request))
    return {"ok": True, "id": aid}


@app.post("/api/accounts/batch")
def api_accounts_batch(body: BatchBody, request: Request, _=Depends(require_auth)):
    ids = [int(i) for i in body.account_ids]
    if not ids:
        raise HTTPException(status_code=400, detail="未选择账号")
    if body.action == "delete":
        for i in ids:
            db.delete_account(i)
        db.audit("批量删除账号", ",".join(map(str, ids)), "", _client_ip(request))
        return {"ok": True, "affected": len(ids)}
    if body.action in ("enable", "disable"):
        for i in ids:
            db.update_account(i, {"enabled": 1 if body.action == "enable" else 0})
        db.audit("批量%s" % ("启用" if body.action == "enable" else "停用"),
                 ",".join(map(str, ids)), "", _client_ip(request))
        return {"ok": True, "affected": len(ids)}
    if body.action == "run":
        res = task_center.enqueue(ids, note="批量执行")
        return {"ok": True, **res}
    raise HTTPException(status_code=400, detail="不支持的动作：%s" % body.action)


@app.post("/api/accounts/probe")
def api_account_probe(body: ProbeBody, _=Depends(require_auth)):
    """用抓到的 openid/access_token 验证登录态，并返回该账号下所有区服角色供选择。不落库。"""
    if not body.openid.strip() or not body.access_token.strip():
        raise HTTPException(status_code=400, detail="openid 与 access_token 必填")
    given_uin = ""
    if str(body.qq_uin or "").strip():
        given_uin = _norm_qq_uin(body.qq_uin)
        if not given_uin:
            raise HTTPException(status_code=400, detail="qq_uin 必须是纯数字 QQ 号")
    cred = checkin.make_credential(body.openid, body.access_token, body.acctype, body.appid)
    try:
        with proxy_pool.system_lease(wait=0):
            c = checkin.HyrzClient(cred, account_id=0)
            s, j, roles = c.role_list()
    except proxy_pool.ProxyError as e:
        raise HTTPException(status_code=503, detail="无可用代理：%s" % type(e).__name__)
    except Exception as e:
        raise HTTPException(status_code=502, detail="AMS 角色查询请求失败: %r" % e)
    if checkin.is_login_expired(j):
        raise HTTPException(status_code=401, detail="登录态已失效，请重新抓取 openid/access_token")
    mr = j.get("modRet") if isinstance(j, dict) else None
    if not isinstance(mr, dict) or str(mr.get("ret")) != "0":
        fr = j.get("flowRet") if isinstance(j, dict) else None
        hint = "g_tk 校验失败" if isinstance(fr, dict) and str(fr.get("iRet")) == "-3" else "角色查询被拒绝"
        raise HTTPException(status_code=502, detail="%s：%s" % (hint, mask(str(j))[:200]))
    return {"ok": True, "roles": roles, "credential": {
        "openid": mask(body.openid), "acctype": cred["acctype"], "appid": cred["appid"], "g_tk": cred["g_tk"]}}


class QrLinkBody(BaseModel):
    platform: str = "qq"          # qq | wx


def _qr_target(platform):
    """按渠道取扫码服务地址与页面密钥。"""
    if (platform or "qq") == "wx":
        return _wxlogin_base(), _wxlogin_key()
    return _qqlogin_base(), _qqlogin_key()


def _qqlogin_base():
    return os.environ.get("HYRZ_QQLOGIN_BASE", "").strip().rstrip("/")


def _qqlogin_key():
    return os.environ.get("HYRZ_QQLOGIN_KEY", "").strip()


def _wxlogin_base():
    return os.environ.get("HYRZ_WXLOGIN_BASE", "").strip().rstrip("/")


def _wxlogin_key():
    return (os.environ.get("HYRZ_WXLOGIN_KEY", "").strip()
            or os.environ.get("HYRZ_QQLOGIN_KEY", "").strip())


@app.get("/api/qrlink/config")
def api_qrlink_config(_=Depends(require_auth)):
    """扫码服务地址与页面密钥（只在登录后下发，前端不硬编码）。"""
    base, key = _qqlogin_base(), _qqlogin_key()
    return {"ok": bool(base and key), "base": base, "key": key,
            "wx_base": _wxlogin_base(), "wx_key": _wxlogin_key(),
            "platforms": ["qq", "wx"], "ttl": 600}


@app.post("/api/qrlink")
def api_qrlink(body: QrLinkBody, _=Depends(require_auth)):
    """生成一条全新的一次性扫码链接（PAGE_KEY 只在服务端使用）。"""
    base, key = _qqlogin_base(), _qqlogin_key()
    if not base or not key:
        raise HTTPException(status_code=503, detail="扫码服务未配置")
    if (body.platform or "qq") == "wx":
        base, key = _wxlogin_base(), _wxlogin_key()
        if not key:
            raise HTTPException(status_code=503, detail="微信扫码服务未配置密钥")
    try:
        r = requests.post(base + "/api/mint?k=" + urllib.parse.quote(key), timeout=15)
        data = r.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail="扫码服务不可用: %s" % type(e).__name__)
    if r.status_code != 200 or not data.get("token"):
        raise HTTPException(status_code=502, detail="生成链接失败: %s" % str(data)[:200])
    db.add_log(None, "", "扫码链接", "info",
               "生成一次性链接 platform=%s token=%s…" % (body.platform, data["token"][:8]))
    return {"ok": True, "token": data["token"], "url": data["url"],
            "expires_at": data.get("expires_at"), "ttl": data.get("ttl", 600),
            "platform": body.platform}


@app.post("/api/qrlink/open")
def api_qrlink_open(body: QrLinkBody, _=Depends(require_auth)):
    """一次性完成：生成链接 + 让扫码服务出登录二维码。返回 {token, sid, qr, state, msg, roles}。

    扫码服务不在本机（如 QQ 的 NapCat 跑在另一台机器）时，本后台到那台机器可能不通，
    此时返回 mode=direct：由浏览器直接内嵌扫码页出码，登录结果仍由扫码服务回调 ingest 入库。
    """
    base, key = _qr_target(body.platform)
    if not base or not key:
        raise HTTPException(status_code=503, detail="扫码服务未配置")
    remote = not re.search(r"(127\.0\.0\.1|localhost|\[::1\])", base)
    if remote and (body.platform or "qq") != "wx":
        url = base + "/?k=" + urllib.parse.quote(key)
        try:
            db.add_log(None, "", "扫码", "info",
                       "出码（浏览器直连） platform=%s base=%s" % (body.platform, base))
        except Exception:
            pass
        return {"ok": True, "mode": "direct", "platform": body.platform, "url": url,
                "base": base, "key": key, "state": "browser",
                "state_text": "在下方框里用手机扫码", "token": "", "sid": "", "qr": "",
                "ttl": 600}
    q = urllib.parse.quote
    try:
        m = requests.post(base + "/api/mint?k=" + q(key), timeout=20).json()
    except Exception as e:
        raise HTTPException(status_code=502, detail="生成链接失败: %s" % type(e).__name__)
    token = (m or {}).get("token") or ""
    if not token:
        raise HTTPException(status_code=502, detail="生成链接失败: %s" % str(m)[:200])
    try:
        r = requests.post(base + "/api/open?t=" + q(token) + "&k=" + q(key),
                          json={}, timeout=180)
        d = r.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail="扫码服务不可用: %s" % type(e).__name__)
    if not isinstance(d, dict):
        d = {}
    d["ok"] = r.status_code == 200
    d["token"] = token
    d["url"] = m.get("url") or d.get("url") or ""
    d["platform"] = body.platform
    d.setdefault("expires_at", m.get("expires_at"))
    d.setdefault("ttl", m.get("ttl", 600))
    try:
        db.add_log(None, "", "扫码", "info",
                   "出码 platform=%s token=%s…" % (body.platform, token[:8]))
    except Exception:
        pass
    return d


@app.get("/api/qrlink/status")
def api_qrlink_status(token: str = "", platform: str = "qq", sid: str = "",
                      _=Depends(require_auth)):
    """查询扫码会话状态：等待扫码 / 已扫码 / 选角色 / 成功 / 过期。"""
    if not token:
        raise HTTPException(status_code=400, detail="token 必填")
    base, key = _qr_target(platform)
    if not base:
        raise HTTPException(status_code=503, detail="扫码服务未配置")
    q = urllib.parse.quote
    url = base + "/api/status?t=" + q(token)
    if key:
        url += "&k=" + q(key)
    if sid:
        url += "&sid=" + q(sid)
    try:
        r = requests.get(url, timeout=30)
        data = r.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail="扫码服务不可用: %s" % type(e).__name__)
    if not isinstance(data, dict):
        data = {}
    data["ok"] = r.status_code == 200
    return data


class QrChooseBody(BaseModel):
    platform: str = "qq"
    sid: str = ""
    roleId: str = ""


@app.post("/api/qrlink/choose")
def api_qrlink_choose(body: QrChooseBody, _=Depends(require_auth)):
    """选定角色 → 扫码服务把该角色入库。"""
    base, key = _qr_target(body.platform)
    if not base or not key:
        raise HTTPException(status_code=503, detail="扫码服务未配置")
    q = urllib.parse.quote
    try:
        r = requests.post(base + "/api/choose?k=" + q(key),
                          json={"sid": body.sid, "roleId": body.roleId}, timeout=90)
        d = r.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail="选择角色失败: %s" % type(e).__name__)
    if not isinstance(d, dict):
        d = {}
    d["ok"] = r.status_code == 200 and bool(d.get("ok", True))
    return d


@app.post("/api/accounts/ingest")
def api_account_ingest(body: IngestBody, request: Request):
    """扫码登录回调入库：共享密钥鉴权；按 openid 指纹+roleId 去重。"""
    expected = os.environ.get("HYRZ_INGEST_KEY", "").strip()
    provided = request.headers.get("x-ingest-key", "")
    if not expected or provided != expected:
        raise HTTPException(status_code=403, detail="ingest key invalid")
    if not body.openid.strip() or not body.access_token.strip():
        raise HTTPException(status_code=400, detail="openid 与 access_token 必填")
    given_uin = ""
    if str(body.qq_uin or "").strip():
        given_uin = _norm_qq_uin(body.qq_uin)
        if not given_uin:
            raise HTTPException(status_code=400, detail="qq_uin 必须是纯数字 QQ 号")
    extra = {"ieg_ams_token": body.ieg_ams_token, "ieg_ams_token_time": body.ieg_ams_token_time,
             "ieg_ams_token_v2": body.ieg_ams_token_v2, "unionid": body.unionid,
             "refresh_token": getattr(body, "refresh_token", ""),
             "token_time": str(int(time.time()))}
    cred = checkin.make_credential(body.openid, body.access_token, body.acctype, body.appid, extra=extra)
    try:
        with proxy_pool.system_lease(wait=0):
            _, j, roles = checkin.HyrzClient(cred, account_id=0).role_list()
    except proxy_pool.ProxyError as e:
        raise HTTPException(status_code=503, detail="无可用代理，无法校验登录态：%s" % type(e).__name__)
    except Exception as e:
        raise HTTPException(status_code=502, detail="AMS 角色查询请求失败: %r" % e)
    if checkin.is_login_expired(j):
        raise HTTPException(status_code=401, detail="登录态已失效")
    if not roles:
        raise HTTPException(status_code=502, detail="该登录态下未查到任何区服角色（QQ 扫码渠道需先在游戏内绑定角色）: %s"
                            % str(json.dumps(j, ensure_ascii=False))[:200])
    want = (body.roleId or "").strip()
    if want:
        picked = [r for r in roles if str(r.get("roleId")) == want]
        if not picked:
            raise HTTPException(status_code=400, detail="指定角色不在该登录态的角色列表中")
        roles = picked
    ohash = db.openid_hash(body.openid)
    link_token = (getattr(body, "link_token", "") or "").strip()
    conn = db.get_conn()
    has_enabled = conn.execute("SELECT COUNT(*) FROM accounts WHERE openid_hash=? AND enabled=1",
                               (ohash,)).fetchone()[0]
    link_used = 0
    if link_token:
        link_used = conn.execute("SELECT COUNT(*) FROM accounts WHERE link_token=?",
                                 (link_token,)).fetchone()[0]
    conn.close()
    if link_token and link_used:
        raise HTTPException(status_code=409, detail="该一次性链接已经入过库，请重新生成链接")
    card_ticket = (getattr(body, "card_ticket", "") or "").strip()
    card_row = None
    if card_ticket:
        card_row = cards.get_by_ticket(card_ticket)
        if not card_row:
            raise HTTPException(status_code=409, detail="卡密凭证无效，请重新输入卡密")
        if card_row["status"] == "bound":
            raise HTTPException(status_code=409, detail="卡密已使用")
        if card_row["status"] in ("disabled", "expired"):
            raise HTTPException(status_code=409, detail="卡密已失效")
    platform = body.acctype if body.acctype in ("qq", "qqmini", "wx") else "qc"
    if getattr(body, "renew", False):
        # QQ 在线静默取码续期：必须由调用方指明「本次上线的是哪个 QQ」以及要续哪些账号。
        # 每个账号都要独立通过 UIN / openid 指纹 / 角色三方核对，不能用“有角色被刷新”冒充全部成功。
        target_uin = given_uin
        if platform != "qqmini":
            raise HTTPException(status_code=400, detail="续期只支持 qqmini 登录态")
        if not target_uin:
            raise HTTPException(status_code=400, detail="续期必须提供 qq_uin")
        requested = []
        for raw_id in list(getattr(body, "renew_account_ids", None) or []):
            try:
                aid = int(raw_id)
            except (TypeError, ValueError):
                aid = 0
            if aid > 0 and aid not in requested:
                requested.append(aid)
        if not requested:
            raise HTTPException(status_code=400, detail="续期必须提供 renew_account_ids（账号级目标）")
        # 基于提交上来的登录态核对，而不是用任意返回角色去猜是哪几个账号。
        min_h = _renew_min_age_hours()
        roles_by_id = {str(r.get("roleId") or ""): r for r in roles}
        renewed, skipped, failed = [], [], []
        for aid in requested:
            acc = db.get_account(aid) or {}
            rid = str(acc.get("roleId") or "")
            if not acc:
                failed.append({"id": aid, "reason": "账号不存在"})
                db.add_log(None, "", "凭证续期", "fail", "账号 #%s 不存在，拒绝续期" % aid)
                continue
            if acc.get("platform") != "qqmini":
                failed.append({"id": aid, "roleId": rid, "reason": "非 qqmini 账号，拒绝凭证续期"})
                db.add_log(aid, acc.get("remark") or "", "凭证续期", "fail", "非 qqmini 账号，拒绝凭证续期")
                continue
            stored_uin = _norm_qq_uin(acc.get("qq_uin"))
            if not stored_uin:
                failed.append({"id": aid, "roleId": rid, "reason": "账号未绑定 QQ UIN，无法确认归属"})
                db.add_log(aid, acc.get("remark") or "", "凭证续期", "fail", "账号未绑定 QQ UIN，无法确认归属")
                continue
            if stored_uin != target_uin:
                failed.append({"id": aid, "roleId": rid, "reason": "当前登录 QQ 与账号绑定 UIN 不一致"})
                db.add_log(aid, acc.get("remark") or "", "凭证续期", "fail",
                           "当前上线 QQ 与账号绑定 UIN 不一致，拒绝写入凭证")
                continue
            if str(acc.get("openid_hash") or "") != ohash:
                failed.append({"id": aid, "roleId": rid, "reason": "登录态 openid 指纹与账号不一致"})
                db.add_log(aid, acc.get("remark") or "", "凭证续期", "fail",
                           "新登录态 openid 指纹与账号不一致，拒绝写入凭证")
                continue
            # 停用账号一律不续期（即使标记过登录失效或请求 force）：启用是续期的硬前置条件。
            # 先于所有凭证校验判断，避免停用重复账号借续期刷新凭证或影响当前在线 QQ。
            if not int(acc.get("enabled") or 0):
                skipped.append({"id": aid, "roleId": rid, "reason": "账号已停用，不续期",
                                "code": "disabled"})
                continue
            is_invalid = bool(int(acc.get("login_invalid") or 0))
            r = roles_by_id.get(rid)
            if not r:
                failed.append({"id": aid, "roleId": rid, "reason": "当前 QQ 登录态下未返回目标角色"})
                db.add_log(aid, acc.get("remark") or "", "凭证续期", "fail",
                           "新登录态未返回该账号的目标角色，凭证未更新")
                continue
            age_h = _token_age_hours(acc.get("token_issued_at") or acc.get("created_at") or "")
            # 登录失效的账号不受“新鲜期”保护，应尽快换到新登录态；force 仅供受鉴权的手动操作使用。
            if not body.force and not is_invalid and age_h is not None and age_h < min_h:
                skipped.append({"id": aid, "roleId": rid, "reason": "凭证仍新鲜", "code": "fresh",
                                "age_hours": age_h})
                continue
            save_error = ""
            try:
                cred_i = checkin.make_credential(body.openid, body.access_token, body.acctype,
                                                 body.appid, role=r, extra=extra)
                saved = db.update_account(aid, {"credential": cred_i, "platform": platform,
                                                "login_invalid": 0, "last_status": ""})
            except Exception as e:
                saved = False
                save_error = "：%s" % type(e).__name__
            if not saved:
                failed.append({"id": aid, "roleId": rid, "reason": "凭证写入失败"})
                db.add_log(aid, acc.get("remark") or "", "凭证续期", "fail", "凭证写入失败" + save_error)
                continue
            db.add_log(aid, acc.get("remark") or r.get("roleName", ""), "凭证续期", "success",
                       "QQ 在线静默取码续期成功（旧凭证 %.1fh）" % (age_h or 0.0))
            renewed.append({"id": aid, "roleId": rid, "roleName": r.get("roleName", ""),
                            "old_age_hours": age_h})
        db.audit("凭证续期", ",".join(str(x) for x in requested),
                 "目标 QQ %s：成功 %d / 新鲜跳过 %d / 失败 %d"
                 % (target_uin, len(renewed), len(skipped), len(failed)))
        return {"ok": not failed, "renew": True, "qq_uin": target_uin,
                "requested": requested, "renewed": renewed, "skipped": skipped, "failed": failed}
    result = []
    for i, r in enumerate(roles):
        cred_i = checkin.make_credential(body.openid, body.access_token, body.acctype,
                                         body.appid, role=r, extra=extra)
        mapped_uin = given_uin if platform == "qqmini" else ""
        data = {"remark": body.remark.strip() or r.get("roleName", ""),
                "platform": platform, "area": r.get("area", ""), "platId": r.get("platId", ""),
                "partition": r.get("partition", ""), "roleId": r.get("roleId", ""),
                "roleName": r.get("roleName", ""), "credential": cred_i, "qq_uin": mapped_uin,
                "enabled": 1 if (want or (i == 0 and not has_enabled)) else 0}
        if link_token:
            existing = db.find_account_by_role(ohash, r.get("roleId", ""))
            if existing:
                # 同一 openid+roleId 已有账号：只刷新凭证，不再重复建号（避免同一角色被调度两次/续期只命中旧号）
                aid, created = existing, False
                patch = {"credential": cred_i, "platform": platform,
                                        "area": r.get("area", ""), "platId": r.get("platId", ""),
                                        "partition": r.get("partition", ""), "roleName": r.get("roleName", ""),
                                        "login_invalid": 0, "last_status": ""}
                if mapped_uin:
                    patch["qq_uin"] = mapped_uin
                db.update_account(aid, patch)
                db.add_log(aid, data["remark"], "扫码链接", "info",
                           "已有同角色账号，已刷新凭证（未重复创建）")
            else:
                aid, created = db.create_role_account(ohash, data, link_token=link_token)
        else:
            aid, created = db.upsert_role_account(ohash, data)
        if want and not created:
            db.update_account(aid, {"enabled": 1})
        result.append({"id": aid, "created": created, "roleId": r.get("roleId", ""),
                       "roleName": r.get("roleName", ""), "partition": r.get("partition", ""),
                       "enabled": bool(db.get_account(aid)["enabled"])})
        if created:
            db.add_log(aid, data["remark"], "创建账号", "info", "QQ 扫码登录自动入库")
    service_until = ""
    if card_row and result:
        ok, res = cards.bind(card_ticket, result[0]["id"], ohash,
                             result[0].get("roleId", ""), result[0].get("roleName", ""),
                             ip=_client_ip(request))
        if not ok:
            raise HTTPException(status_code=409, detail="卡密绑定失败：%s" % res)
        service_until = res.get("service_until", "")
        db.add_log(result[0]["id"], result[0].get("roleName", ""), "卡密绑定", "success",
                   "卡密 %s 绑定成功，服务至 %s" % (card_row.get("code_mask", ""), service_until))
    db.audit("扫码入库", ",".join(str(x["id"]) for x in result), "共 %d 个角色" % len(result))

    # 扫完码立刻签一次：qqmini/qc 登录态实测只有 ~24h，等到 23:00 常常正好过期。
    # 入队失败不影响入库结果。
    autorun = []
    if os.environ.get("HYRZ_AUTORUN_AFTER_INGEST", "1") != "0":
        for x in result:
            if not x.get("enabled"):
                continue
            try:
                q = task_center.enqueue([x["id"]], note="扫码入库自动签到")
                autorun.extend(q.get("queued") or [])
            except Exception as e:
                try:
                    db.add_log(x["id"], "", "扫码", "info", "自动签到入队失败: %r" % (e,))
                except Exception:
                    pass
        if autorun:
            try:
                db.add_log(None, "", "扫码", "info",
                           "扫码入库后自动入队执行：%s" % ",".join(str(i) for i in autorun))
            except Exception:
                pass

    return {"ok": True, "roles": result, "service_until": service_until,
            "card_mask": (card_row or {}).get("code_mask", ""), "autorun": autorun}


def _renew_min_age_hours():
    """凭证签发满多少小时后才允许续期（避免频繁换票）。"""
    try:
        return float(os.environ.get("HYRZ_RENEW_MIN_AGE_HOURS", "6") or 6)
    except Exception:
        return 6.0


@app.get("/api/accounts/renew_need")
def api_accounts_renew_need(request: Request, force: bool = False):
    """123 主机续期线程轮询：返回当前需要续期的 QQ 小程序账号数（ingest key 鉴权）。"""
    expected = os.environ.get("HYRZ_INGEST_KEY", "").strip()
    if not expected or request.headers.get("x-ingest-key", "") != expected:
        raise HTTPException(status_code=403, detail="ingest key invalid")
    min_h = _renew_min_age_hours()
    need = []
    for a in db.list_accounts():
        if a.get("platform") != "qqmini":
            continue
        # 续期待办只面向启用中的 qqmini 账号；停用账号无论是否标记登录失效、
        # 也不论 force/manual，都不得进入待办，更不能驱动切换 QQ 或触发告警。
        if not int(a.get("enabled") or 0):
            continue
        is_invalid = bool(int(a.get("login_invalid") or 0))
        # 已确认本地快速登录凭证失效的账号在用户重新扫码前不再进入待办：
        # 避免每轮重复切换/注销/告警；扫码入库新凭证时由 update_account 自动清除该状态。
        if a.get("renew_rescan_required"):
            continue
        age_h = _token_age_hours(a.get("token_issued_at") or a.get("created_at") or "")
        if force or is_invalid or age_h is None or age_h >= min_h:
            need.append({"id": a.get("id"), "roleId": a.get("roleId"),
                         "qq_uin": _norm_qq_uin(a.get("qq_uin")),
                          "login_invalid": 1 if is_invalid else 0, "age_hours": age_h,
                          "rescan_required": 0})
    return {"ok": True, "needed": len(need), "min_age_hours": min_h, "accounts": need}


@app.post("/api/accounts/renew_alert")
def api_accounts_renew_alert(body: RenewAlertBody, request: Request):
    """123 续期线程重试耗尽后的告警入口（ingest key 鉴权）。

    只记账号编号/角色/失败阶段，绝不接受或打印凭证。通知通道未启用时仍落面板日志与审计。
    """
    expected = os.environ.get("HYRZ_INGEST_KEY", "").strip()
    if not expected or request.headers.get("x-ingest-key", "") != expected:
        raise HTTPException(status_code=403, detail="ingest key invalid")
    uin = _norm_qq_uin(body.qq_uin)
    ids = []
    for raw_id in list(body.account_ids or []):
        try:
            aid = int(raw_id)
        except (TypeError, ValueError):
            aid = 0
        if aid > 0 and aid not in ids:
            ids.append(aid)
    detail = str(body.detail or "").strip()[:500] or "QQ 静默续期失败"
    attempts = max(0, int(body.attempts or 0))
    rescan_required = bool(body.rescan_required)
    accounts_by_id = {}
    if ids:
        for aid in ids:
            accounts_by_id[aid] = db.get_account(aid) or {}
    already_marked = []
    pre_marked = False
    if rescan_required and uin and not ids:
        # 掉线守护重报：账号此前已标记「需要重新扫码」时已退出 renew_need，
        # 续期线程拿不到账号编号；按 QQ 反查该 QQ 下所有启用 qqmini 账号补齐
        # （已标记的只做去重，未标记的照常标记）。
        for a in db.list_accounts():
            if (a.get("platform") == "qqmini" and int(a.get("enabled") or 0)
                    and _norm_qq_uin(a.get("qq_uin")) == uin):
                ids.append(int(a["id"]))
                accounts_by_id[a["id"]] = a
                if a.get("renew_rescan_required"):
                    already_marked.append(int(a["id"]))
    labels = []
    for aid in ids:
        acc = accounts_by_id.get(aid) or {}
        name = str(acc.get("remark") or acc.get("roleName") or "").strip()
        labels.append("#%s%s" % (aid, (" " + name) if name else ""))
    affected = "、".join(labels) or "未解析到账号"
    marked = []
    if rescan_required:
        # 只标记本次失败且确实归属该 QQ 的启用 qqmini 账号；不误伤停用号、其它 QQ 或其它渠道。
        if uin:
            for aid in ids:
                acc = accounts_by_id.get(aid) or {}
                if (acc and acc.get("platform") == "qqmini" and int(acc.get("enabled") or 0)
                        and _norm_qq_uin(acc.get("qq_uin")) == uin):
                    if aid in already_marked:
                        pre_marked = True
                        continue
                    db.update_account(aid, {
                        "renew_rescan_required": 1,
                        "renew_rescan_reason": "快速登录凭证已失效，需要重新扫码：%s" % detail,
                        "renew_rescan_at": _nowcn().strftime("%Y-%m-%d %H:%M:%S"),
                    })
                    marked.append(aid)
        if pre_marked and not marked:
            # 这些账号之前已标记过、本次没有新增：掉线守护的重复上报，不再重复刷日志/通知。
            return {"ok": True, "logged": False, "notified": [], "rescan_required": True,
                    "marked": [], "already_marked": already_marked, "duplicate": True}
        title = "QQ 续期暂停：需要重新扫码" + ("（QQ %s）" % uin if uin else "")
        text = (
            "QQ %s 的快速登录凭证已失效，需要重新扫码。\n"
            "受影响账号：%s\n"
            "处理方式：请用该 QQ 重新扫码登录「火影情报社」。入库成功后系统会自动清除「需要重新扫码」状态并恢复自动续期。\n"
            "系统已暂停这些账号的自动续期，不会每轮反复注销/重试。其它 QQ 的续期不受影响。\n"
            "NapCat 返回：%s"
        ) % (uin or "未知", affected, detail)
    else:
        title = "QQ 续期失败" + ("（QQ %s）" % uin if uin else "")
        text = "已尝试 %d 次。%s\n涉及账号：%s" % (attempts, detail, affected)
    if ids:
        for aid in ids:
            acc = accounts_by_id.get(aid) or {}
            log_detail = (("需要重新扫码（快速登录凭证已失效）：" + detail)
                          if aid in marked else detail)
            db.add_log(aid, acc.get("remark") or "", "续期告警", "fail", log_detail)
    else:
        db.add_log(None, "", "续期告警", "fail", detail)
    db.audit("续期告警", ",".join(str(x) for x in ids),
             "QQ %s，尝试 %d 次%s：%s" % (uin or "?", attempts,
                                       "，已标记需重新扫码" if rescan_required else "", detail))
    notified = []
    try:
        for r in notify.send(title, text, level="error"):
            notified.append({"channel": r.get("channel"), "ok": bool(r.get("ok")),
                             "status": r.get("status")})
    except Exception as e:
        notified.append({"channel": "notify", "ok": False, "error": type(e).__name__})
    return {"ok": True, "logged": True, "notified": notified,
            "rescan_required": rescan_required, "marked": marked}


@app.get("/api/accounts/{account_id}")
def api_account_get(account_id: int, _=Depends(require_auth)):
    a = db.get_account(account_id)
    if not a:
        raise HTTPException(status_code=404, detail="账号不存在")
    return a


@app.get("/api/accounts/{account_id}/detail")
def api_account_detail(account_id: int, days: int = 30, _=Depends(require_auth)):
    a = db.get_account(account_id)
    if not a:
        raise HTTPException(status_code=404, detail="账号不存在")
    hist = db.account_daily_history(account_id, days=days)
    rewards, total, by_kind, _ = db.list_rewards(account_id=account_id, limit=20)
    scan = task_center.scan_state()
    s = next((x for x in scan["accounts"] if x["account_id"] == account_id), None)
    return {
        "account": a,
        "history": hist,
        "logs": db.recent_logs_for_account(account_id, limit=30),
        "rewards": rewards,
        "rewards_total": total,
        "rewards_by_kind": by_kind,
        "scan": s,
        "token_age_days": _token_age_days(a.get("token_issued_at") or a.get("created_at")),
        "token_age_hours": _token_age_hours(a.get("token_issued_at") or a.get("created_at")),
        "token_issued_at": a.get("token_issued_at") or a.get("created_at") or "",
    }


def _token_age_days(ts):
    if not ts:
        return None
    try:
        dt = datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S")
        return max(0, (_nowcn().replace(tzinfo=None) - dt).days)
    except Exception:
        return None


def _token_age_hours(ts):
    """凭证签发至今多少小时。qc/qqmini 无公开有效期，靠这个观察真实寿命。"""
    if not ts:
        return None
    try:
        dt = datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S")
        return round(max(0.0, (_nowcn().replace(tzinfo=None) - dt).total_seconds() / 3600.0), 1)
    except Exception:
        return None


@app.put("/api/accounts/{account_id}")
def api_account_update(account_id: int, body: AccountUpdateBody, request: Request, _=Depends(require_auth)):
    # exclude_unset 很关键：只更新调用方实际提交的字段，省略 proxy_id 时保留现有绑定。
    data = body.model_dump(exclude_unset=True)
    if body.qq_uin is not None:
        raw_uin = str(body.qq_uin).strip()
        if raw_uin:
            data["qq_uin"] = _norm_qq_uin(raw_uin)
            if not data["qq_uin"]:
                raise HTTPException(status_code=400, detail="qq_uin 必须是纯数字 QQ 号")
        else:
            data["qq_uin"] = ""
    try:
        updated = db.update_account(account_id, data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not updated:
        raise HTTPException(status_code=404, detail="账号不存在")
    db.audit("更新账号", str(account_id), body.remark, _client_ip(request))
    return {"ok": True}


@app.post("/api/accounts/{account_id}/proxy")
def api_account_bind_proxy(account_id: int, body: AccountProxyBody, request: Request,
                           _=Depends(require_auth)):
    """显式固定绑定/解绑账号代理；改绑立即作废旧租约。"""
    try:
        proxy_pool.set_account_proxy(account_id, body.proxy_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.audit("账号绑定代理", "%s->%s" % (account_id, body.proxy_id),
             "手动改绑代理", _client_ip(request))
    return {"ok": True}


@app.delete("/api/accounts/{account_id}")
def api_account_delete(account_id: int, request: Request, _=Depends(require_auth)):
    a = db.get_account(account_id)
    if not a:
        raise HTTPException(status_code=404, detail="账号不存在")
    db.delete_account(account_id)
    db.audit("删除账号", str(account_id), a.get("remark") or a.get("roleName"), _client_ip(request))
    return {"ok": True}


@app.post("/api/accounts/{account_id}/toggle")
def api_account_toggle(account_id: int, request: Request, _=Depends(require_auth)):
    a = db.get_account(account_id)
    if not a:
        raise HTTPException(status_code=404, detail="账号不存在")
    new = 0 if a["enabled"] else 1
    db.update_account(account_id, {"enabled": new})
    db.audit("启用账号" if new else "停用账号", str(account_id), a.get("remark"), _client_ip(request))
    return {"ok": True, "enabled": new}


@app.post("/api/accounts/{account_id}/run")
def api_account_run(account_id: int, _=Depends(require_auth)):
    a = db.get_account(account_id)
    if not a:
        raise HTTPException(status_code=404, detail="账号不存在")
    res = task_center.enqueue([account_id], note="手动执行")
    return {"ok": True, "msg": "已加入执行队列", **res}


@app.post("/api/run")
def api_run_all(_=Depends(require_auth)):
    res = scheduler.run_manual_all("手动全量执行")
    return {"ok": True, **res}


# ---------------- 代理池 ----------------
@app.get("/api/proxies")
def api_proxies(_=Depends(require_auth)):
    """代理列表与租约概况；永不返回密码或带凭据的 URL。"""
    s = proxy_pool.status_summary()
    proxies = s.pop("proxies")
    return {"ok": True, "proxies": proxies, **s, "health_enabled": proxy_pool.health_enabled()}


@app.post("/api/proxies")
def api_proxy_create(body: ProxyBody, request: Request, _=Depends(require_auth)):
    data = body.model_dump()
    data.pop("clear_password", None)
    if not str(data.get("password") or ""):
        data["password"] = None
    try:
        p = proxy_pool.create_proxy(data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.audit("新增代理", str(p["id"]), "%s://%s:%s" % (p["scheme"], p["host"], p["port"]),
             _client_ip(request))
    return {"ok": True, "id": p["id"], "proxy": p}


@app.put("/api/proxies/{proxy_id}")
def api_proxy_update(proxy_id: int, body: ProxyBody, request: Request,
                     _=Depends(require_auth)):
    data = body.model_dump(exclude_unset=True)
    if body.clear_password:
        data["password"] = ""
    if body.clear_username:
        # 清空认证用户名必然同时清空该认证的密码，避免残留无法使用的认证信息。
        data["username"] = ""
        data["password"] = None
    # 前端留空代表保持原密码：未传或空串均不覆盖（clear_password 显式清空除外）。
    if not body.clear_password and not body.clear_username and not str(data.get("password") or ""):
        data.pop("password", None)
    data.pop("clear_password", None)
    data.pop("clear_username", None)
    try:
        p = proxy_pool.update_proxy(proxy_id, data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not p:
        raise HTTPException(status_code=404, detail="代理不存在")
    db.audit("更新代理", str(proxy_id), "%s://%s:%s" % (p["scheme"], p["host"], p["port"]),
             _client_ip(request))
    return {"ok": True, "proxy": p}


@app.delete("/api/proxies/{proxy_id}")
def api_proxy_delete(proxy_id: int, request: Request, _=Depends(require_auth)):
    if not proxy_pool.get_proxy(proxy_id):
        raise HTTPException(status_code=404, detail="代理不存在")
    try:
        proxy_pool.delete_proxy(proxy_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    db.audit("删除代理", str(proxy_id), "手动删除", _client_ip(request))
    return {"ok": True}


@app.post("/api/proxies/{proxy_id}/check")
def api_proxy_check(proxy_id: int, _=Depends(require_auth)):
    if not proxy_pool.get_proxy(proxy_id):
        raise HTTPException(status_code=404, detail="代理不存在")
    res = proxy_pool.health_check(proxy_id)
    return {"ok": True, "result": res}


# ---------------- 任务中心 ----------------
@app.post("/api/tasks/scan")
def api_tasks_scan(_=Depends(require_auth)):
    return task_center.start_scan()


@app.get("/api/tasks/scan")
def api_tasks_scan_state(_=Depends(require_auth)):
    return task_center.scan_state()


@app.post("/api/tasks/queue")
def api_tasks_queue(body: QueueBody, _=Depends(require_auth)):
    ids = list(body.account_ids)
    if body.all_enabled or not ids:
        ids = [a["id"] for a in db.list_accounts() if a["enabled"]]
    if not ids:
        raise HTTPException(status_code=400, detail="没有可执行的账号")
    return {"ok": True, **task_center.enqueue(ids, note=body.note or "任务中心执行")}


@app.get("/api/tasks/queue")
def api_tasks_queue_state(limit: int = 50, _=Depends(require_auth)):
    return task_center.queue_state(limit=limit)


@app.post("/api/tasks/cancel/{job_id}")
def api_tasks_cancel(job_id: str, _=Depends(require_auth)):
    return task_center.cancel(job_id)


@app.post("/api/tasks/retry/{job_id}")
def api_tasks_retry(job_id: str, _=Depends(require_auth)):
    return task_center.retry(job_id)


@app.get("/api/tasks/types")
def api_tasks_types(_=Depends(require_auth)):
    cfg = config_store.load()
    return {"auto": [{"index": k, "name": task_center.TASK_NAMES.get(k, k),
                      "enabled": bool((cfg["modules"]["task_types"] or {}).get(k, True))}
                     for k in config_store.AUTO_TASK_KEYS],
            "manual": [{"index": k, "name": task_center.TASK_NAMES.get(k, k)}
                       for k in checkin.MANUAL_TASKS]}


# ---------------- 奖励台账 ----------------
@app.get("/api/rewards")
def api_rewards(account_id: Optional[int] = None, date_from: Optional[str] = None,
                date_to: Optional[str] = None, kind: Optional[str] = None,
                limit: int = 100, offset: int = 0, _=Depends(require_auth)):
    rows, total, by_kind, by_account = db.list_rewards(
        account_id=account_id, date_from=date_from, date_to=date_to, kind=kind,
        limit=limit, offset=offset)
    return {"rewards": rows, "total": total, "by_kind": by_kind, "by_account": by_account}


@app.get("/api/rewards/export")
def api_rewards_export(account_id: Optional[int] = None, date_from: Optional[str] = None,
                       date_to: Optional[str] = None, kind: Optional[str] = None,
                       _=Depends(require_auth)):
    def gen():
        buf = io.StringIO()
        buf.write("\ufeff")
        w = csv.writer(buf)
        w.writerow(["日期", "时间", "账号", "角色", "类型", "奖励", "礼包ID", "数量", "来源"])
        yield buf.getvalue()
        for r in db.iter_rewards(account_id=account_id, date_from=date_from,
                                 date_to=date_to, kind=kind):
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow([r.get("run_date"), r.get("created_at"), r.get("account_remark"),
                        r.get("account_role"), r.get("kind"), r.get("name"),
                        r.get("package_id"), r.get("count"), r.get("source")])
            yield buf.getvalue()
    name = "rewards-%s.csv" % _nowcn().strftime("%Y%m%d-%H%M%S")
    return StreamingResponse(gen(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": "attachment; filename=%s" % name})


# ---------------- 日志中心 ----------------
@app.get("/api/logs")
def api_logs(account_id: Optional[int] = None, run_date: Optional[str] = None,
             result: Optional[str] = None, action: Optional[str] = None,
             channel: Optional[str] = None, keyword: Optional[str] = None,
             date_from: Optional[str] = None, date_to: Optional[str] = None,
             after_id: Optional[int] = None,
             limit: int = 100, offset: int = 0, _=Depends(require_auth)):
    logs, total = db.list_logs(account_id=account_id, run_date=run_date, result=result,
                               action=action, channel=channel, keyword=keyword,
                               date_from=date_from, date_to=date_to, after_id=after_id,
                               limit=max(1, min(500, limit)), offset=offset)
    return {"logs": logs, "total": total}


@app.get("/api/logs/dates")
def api_log_dates(_=Depends(require_auth)):
    return {"dates": db.log_dates(90)}


@app.get("/api/logs/channels")
def api_log_channels(_=Depends(require_auth)):
    return {"channels": list(db.CHANNELS)}


header_cols = ["run_date", "run_time", "channel", "account_remark", "account_role",
               "action", "result", "detail"]


@app.get("/api/logs/export")
def api_logs_export(account_id: Optional[int] = None, run_date: Optional[str] = None,
                    result: Optional[str] = None, action: Optional[str] = None,
                    channel: Optional[str] = None, keyword: Optional[str] = None,
                    date_from: Optional[str] = None, date_to: Optional[str] = None,
                    fmt: str = "csv", _=Depends(require_auth)):
    cols = header_cols
    cn = ["日期", "时间", "频道", "账号", "角色", "动作", "结果", "详情"]

    def gen_csv():
        buf = io.StringIO()
        buf.write("\ufeff")
        w = csv.writer(buf)
        w.writerow(cn)
        yield buf.getvalue()
        for r in db.iter_logs(account_id=account_id, run_date=run_date, result=result,
                              action=action, channel=channel, keyword=keyword,
                              date_from=date_from, date_to=date_to):
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow([r.get(c) for c in cols])
            yield buf.getvalue()

    stamp = _nowcn().strftime("%Y%m%d-%H%M%S")
    if fmt == "zip":
        tmp = io.BytesIO()
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            buf = io.StringIO()
            buf.write("\ufeff")
            w = csv.writer(buf)
            w.writerow(cn)
            for r in db.iter_logs(account_id=account_id, run_date=run_date, result=result,
                                  action=action, channel=channel, keyword=keyword,
                                  date_from=date_from, date_to=date_to):
                w.writerow([r.get(c) for c in cols])
            z.writestr("logs-%s.csv" % stamp, buf.getvalue())
            z.writestr("README.txt", "火影情报社签到日志导出\n生成时间: %s\n筛选: account=%s date=%s~%s channel=%s result=%s keyword=%s\n"
                       % (_nowcn().strftime("%Y-%m-%d %H:%M:%S"), account_id, date_from,
                          date_to, channel, result, keyword))
        return Response(content=tmp.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition": "attachment; filename=logs-%s.zip" % stamp})
    return StreamingResponse(gen_csv(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": "attachment; filename=logs-%s.csv" % stamp})


# ---------------- 配置中心 ----------------
_SECRET_CONFIG_KEYS = {
    "network": ("ulink_proxy_key",),
    "notify": ("webhook_url", "serverchan_key", "telegram_token"),
}


def _public_config(cfg):
    """配置响应只暴露脱敏信息；原始密钥不进入浏览器状态或 API 缓存。"""
    safe = json.loads(json.dumps(cfg))
    for section, keys in _SECRET_CONFIG_KEYS.items():
        box = safe.get(section)
        if not isinstance(box, dict):
            continue
        for key in keys:
            value = box.get(key) or ""
            box[f"has_{key}"] = bool(value)
            box[f"{key}_masked"] = mask(value) if value else ""
            box[key] = ""
    return safe


def _validated_clear_secrets(paths):
    """只接受已知密钥路径，避免把任意 JSON 键当成删除指令。"""
    allowed = {"%s.%s" % (section, key) for section, keys in _SECRET_CONFIG_KEYS.items() for key in keys}
    result = set()
    for path in (paths or []):
        if path not in allowed:
            raise HTTPException(status_code=400, detail="未知的密钥字段：%s" % path)
        result.add(path)
    return result


def _preserve_config_secrets(incoming, current, clear_secrets=()):
    """编辑/恢复不含密钥的脱敏视图时保留原值；打码值和空值永远不能覆盖密钥。

    current 必须是数据库实际保存的配置（load_stored），不能包含环境变量兜底值，
    否则部署环境里的密钥会被持久化进数据库。has_* / *_masked 是响应派生字段，
    写回前一律剔除，避免污染配置。
    """
    out = json.loads(json.dumps(incoming))
    clear = set(clear_secrets or ())
    for section, keys in _SECRET_CONFIG_KEYS.items():
        old_box = current.get(section) or {}
        box = out.get(section)
        if not isinstance(box, dict):
            if any("%s.%s" % (section, key) in clear for key in keys):
                box = {}
                out[section] = box
            else:
                continue
        if not isinstance(box, dict):
            continue
        for key in keys:
            box.pop("has_" + key, None)
            box.pop(key + "_masked", None)
            old = old_box.get(key) or ""
            value = box.get(key)
            if "%s.%s" % (section, key) in clear:
                # 显式清空与“留空保持不变”区分开；清空后仍可能由部署环境变量兜底。
                box[key] = ""
            elif old and (not value or value == mask(old) or value in ("••••••", "******")):
                box[key] = old
            elif not old and (not value or value in ("••••••", "******")):
                box.pop(key, None)
    return out


@app.get("/api/config")
def api_config(_=Depends(require_auth)):
    cfg = config_store.load()
    return {"config": _public_config(cfg), "defaults": _public_config(config_store.DEFAULTS),
            "restart_required": []}


@app.put("/api/config")
def api_config_patch(body: ConfigBody, request: Request, _=Depends(require_auth)):
    clear = _validated_clear_secrets(body.clear_secrets)
    incoming = _preserve_config_secrets(body.patch, config_store.load_stored(), clear)
    cfg = config_store.patch(incoming)
    changed = sorted(set((body.patch or {}).keys()) | {s for s, _ in _SECRET_CONFIG_KEYS.items() if any(p.startswith(s + ".") for p in clear)})
    detail = ",".join(changed) + ((" | cleared:" + ",".join(sorted(clear))) if clear else "")
    db.audit("修改配置", detail, "", _client_ip(request))
    return {"ok": True, "config": _public_config(cfg)}


@app.put("/api/config/raw")
def api_config_raw(body: ConfigRawBody, request: Request, _=Depends(require_auth)):
    """高级：整份 JSON 覆盖。校验失败返回 400，不动现有配置。"""
    if not isinstance(body.config, dict) or not body.config:
        raise HTTPException(status_code=400, detail="配置必须是非空 JSON 对象")
    unknown = [k for k in body.config.keys() if k not in config_store.DEFAULTS]
    clear = _validated_clear_secrets(body.clear_secrets)
    incoming = _preserve_config_secrets(body.config, config_store.load_stored(), clear)
    cfg = config_store.save(incoming)
    detail = ",".join(unknown) or "已知键"
    if clear:
        detail += " | cleared:" + ",".join(sorted(clear))
    db.audit("覆盖配置(JSON)", detail, "", _client_ip(request))
    return {"ok": True, "config": _public_config(cfg), "unknown_keys": unknown, "cleared_secrets": sorted(clear)}


@app.post("/api/config/reset")
def api_config_reset(request: Request, _=Depends(require_auth)):
    cfg = config_store.reset()
    db.audit("重置配置", "defaults", "", _client_ip(request))
    return {"ok": True, "config": _public_config(cfg)}


@app.get("/api/config/backup")
def api_config_backup(request: Request, _=Depends(require_auth)):
    # 备份文件会落到浏览器下载目录，绝不能在文件里放明文密钥；恢复时留空字段保留原密钥。
    cfg = _public_config(config_store.load())
    data = json.dumps(cfg, ensure_ascii=False, indent=2)
    db.audit("下载配置备份", "config", "", _client_ip(request))
    name = "config-%s.json" % _nowcn().strftime("%Y%m%d-%H%M%S")
    return Response(content=data.encode("utf-8"), media_type="application/json",
                    headers={"Content-Disposition": "attachment; filename=%s" % name})


@app.post("/api/config/restore")
def api_config_restore(body: ConfigRawBody, request: Request, _=Depends(require_auth)):
    if not isinstance(body.config, dict) or not body.config:
        raise HTTPException(status_code=400, detail="配置必须是非空 JSON 对象")
    incoming = _preserve_config_secrets(body.config, config_store.load_stored())
    cfg = config_store.save(incoming)
    db.audit("恢复配置", "from-backup", "", _client_ip(request))
    return {"ok": True, "config": _public_config(cfg)}


@app.post("/api/config/test/network")
def api_config_test_network(_=Depends(require_auth)):
    checks = [c for c in sysinfo.health()["checks"] if c["key"] in ("ams", "ulink")]
    return {"ok": all(c["ok"] for c in checks), "checks": checks}


@app.post("/api/config/test/notify")
def api_config_test_notify(_=Depends(require_auth)):
    res = notify.test()
    ok = all(r.get("ok") for r in res)
    return {"ok": ok, "results": res}


# ---------------- 安全 / 审计 ----------------
@app.get("/api/security/audit")
def api_audit(limit: int = 100, offset: int = 0, action: Optional[str] = None,
              _=Depends(require_auth)):
    rows, total = db.list_audit(limit=min(500, limit), offset=offset, action=action)
    return {"audit": rows, "total": total}


# ---------------- 兼容旧设置接口 ----------------
@app.get("/api/settings")
def api_settings(_=Depends(require_auth)):
    cfg = config_store.load()
    return {
        "schedule_enabled": cfg["schedule"]["enabled"],
        "jitter_min": cfg["schedule"]["jitter_min"],
        "jitter_max": cfg["schedule"]["jitter_max"],
        "db_path": db.DB_PATH,
        "fernet_from_env": bool(os.environ.get("FERNET_KEY")),
    }


# ---------------- 凭证抓取帮助 ----------------
@app.get("/api/capture-help")
def api_capture_help(_=Depends(require_auth)):
    return {
        "steps": [
            "【可选扫码】如已自行部署 qqlogin/ 扫码服务并配置 HYRZ_QQLOGIN_* 环境变量，可在「账号管理 → 扫码登录」中用手机 QQ/微信扫码并选择角色入库",
            "【手动抓包】启动抓包工具（mitmproxy / Charles / Fiddler），让微信小程序流量经过抓包代理",
            "触发一次签到或打开福利站，在抓包结果里找 x8m8.ams.game.qq.com 或 ulinkact.game.qq.com 的请求",
            "复制该请求的整段 Cookie（含 openid / access_token / acctype / appid），在「新建账号」里粘贴即可自动识别",
            "g_tk 为固定常量 1842395457（小程序对固定串 a1b2c3 做 hash33），无需手填",
            "点「查询该登录态下的区服角色」，选中角色后自动填入 area/platId/partition/roleId/roleName",
            "保存即可；access_token 失效后在「更新凭证」里重复以上步骤",
        ],
        "note": "access_token 有效期通常较长（数天至数月），失效后需重新扫码或重抓。",
        "g_tk_formula": "g_tk = hash33('a1b2c3') = 1842395457（固定常量，与 access_token 无关）",
    }


# ---------------- 静态前端 ----------------
@app.middleware("http")
async def _no_cache_static(request, call_next):
    """前端资源禁缓存：避免 CDN/浏览器拿到旧 JS 导致页面白屏。"""
    resp = await call_next(request)
    path = request.url.path
    if path.startswith("/static/") or path == "/" or path.endswith(".html"):
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp


if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/")
    def index():
        return FileResponse(os.path.join(STATIC_DIR, "index.html"))


# ---------------- 启动 ----------------
@app.on_event("startup")
def _startup():
    db.init_db()
    proxy_pool.apply_config()
    proxy_pool.start_health_monitor()
    cards.init()
    config_store.apply()
    initial_pw = auth.ensure_admin_password()
    if initial_pw:
        print("\n" + "=" * 56)
        print("  首次启动：已生成后台管理员密码：%s" % initial_pw)
        print("  请立即登录后台并在「设置」中修改密码。")
        print("=" * 56 + "\n")
    scheduler.start_scheduler()
    try:
        sysinfo.maybe_auto_backup()
    except Exception as e:
        print("[startup] 自动备份跳过：%s" % e)
    print("[startup] 调度器已启动，版本 %s" % APP_VERSION)


# ============================ 卡密系统 ============================

class CardBatchBody(BaseModel):
    count: int = 10
    plan_days: int = 30
    note: str = ""
    channel: str = ""
    valid_days: int = 0


class CardVerifyBody(BaseModel):
    code: str = ""
    s: str = ""


@app.post("/api/cards/batch")
def api_cards_batch(body: CardBatchBody, request: Request, _=Depends(require_auth)):
    """批量生成卡密（明文只在本次响应里出现一次，之后只能导出）。"""
    r = cards.batch_create(body.count, body.plan_days, body.note, body.channel,
                           body.valid_days, ip=_client_ip(request))
    db.audit("生成卡密", r["batch"], "共 %d 张 / %d 天" % (r["count"], r["plan_days"]),
             _client_ip(request))
    return {"ok": True, **r}


@app.get("/api/cards")
def api_cards_list(status: str = "", keyword: str = "", page: int = 1,
                   page_size: int = 20, _=Depends(require_auth)):
    rows, total = cards.list_cards(status or None, keyword or None, page, page_size)
    return {"ok": True, "rows": rows, "total": total, "stats": cards.stats()}


@app.get("/api/cards/stats")
def api_cards_stats(_=Depends(require_auth)):
    return {"ok": True, "stats": cards.stats()}


@app.get("/api/cards/export")
def api_cards_export(request: Request, status: str = "unused", _=Depends(require_auth)):
    """导出卡密明文（CSV），用于闲鱼自动发货；导出留痕。"""
    rows = cards.export_codes(status, ip=_client_ip(request))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["卡密", "套餐天数", "状态", "备注", "渠道", "生成时间", "卡密有效期"])
    for r in rows:
        w.writerow([r["code"], r["plan_days"], r["status"], r["note"], r["channel"],
                    r["created_at"], r["expires_at"] or "永久"])
    data = ("\ufeff" + buf.getvalue()).encode("utf-8")
    fn = "cards_%s_%s.csv" % (status or "all", _nowcn().strftime("%Y%m%d%H%M%S"))
    return Response(content=data, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=%s" % fn})


@app.get("/api/cards/audit")
def api_cards_audit(limit: int = 100, offset: int = 0, action: str = "",
                    _=Depends(require_auth)):
    return {"ok": True, "rows": cards.list_audit(limit, offset, action or None)}


@app.post("/api/cards/{card_id}/disable")
def api_cards_disable(card_id: int, request: Request, _=Depends(require_auth)):
    ok, err = cards.disable(card_id, ip=_client_ip(request))
    if not ok:
        raise HTTPException(status_code=400, detail=err)
    return {"ok": True}


@app.post("/api/cards/{card_id}/enable")
def api_cards_enable(card_id: int, request: Request, _=Depends(require_auth)):
    ok, err = cards.enable(card_id, ip=_client_ip(request))
    if not ok:
        raise HTTPException(status_code=400, detail=err)
    return {"ok": True}


@app.post("/api/cards/{card_id}/unbind")
def api_cards_unbind(card_id: int, request: Request, _=Depends(require_auth)):
    ok, err = cards.unbind(card_id, ip=_client_ip(request))
    if not ok:
        raise HTTPException(status_code=400, detail=err)
    return {"ok": True}


@app.get("/api/cards/link")
def api_cards_link(days: int = 30, _=Depends(require_auth)):
    """生成一条带签名的扫码登录链接（发给买家）。"""
    sig = cards.make_link(days)
    base = os.environ.get("HYRZ_CARD_PAGE", "").strip().rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="未配置 HYRZ_CARD_PAGE（卡密扫码页地址）")
    return {"ok": True, "url": base + "/?s=" + sig, "s": sig, "ttl_days": days}


@app.post("/api/card/verify")
def api_card_verify(body: CardVerifyBody, request: Request):
    """公开接口：扫码页校验卡密（限流防爆破）。"""
    ip = _client_ip(request)
    ok, res = cards.verify(body.code, ip=ip)
    if not ok:
        raise HTTPException(status_code=403, detail=res)
    return {"ok": True, **res}


@app.get("/api/card/info")
def api_card_info(ticket: str = ""):
    """公开接口：查询卡密凭证当前状态（是否已绑定 / 服务到期）。"""
    d = cards.get_by_ticket(ticket)
    if not d:
        return {"ok": False, "status": "invalid", "status_text": "凭证无效"}
    return {"ok": True, "card_id": d["id"], "mask": d["code_mask"], "status": d["status"],
            "status_text": d["status_text"], "plan_days": d["plan_days"],
            "service_until": d["service_until"], "bound_role_name": d["bound_role_name"],
            "bound_at": d["bound_at"], "expires_at": d["expires_at"]}


@app.on_event("shutdown")
def _shutdown():
    proxy_pool.stop_health_monitor()
    scheduler.shutdown_scheduler()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8080)
