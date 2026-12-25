#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
火影情报社 · QQ 扫码取登录态服务
跑在装有 NapCat(QQ NT) 的服务器上。流程：
  打开链接 → 展示 QQ 登录二维码 → 手机 QQ 扫码确认 → QQ NT 在线 → 取 qq.login 授权码(code)
  → AMS qqCodeToSession 换 openid/access_token → 回调签到后台 /api/accounts/ingest 入库
  → QQ 保持在线，后台线程定时静默取码续期 qqmini 登录态（KEEP_QQ_ONLINE=0 时退回「用完即注销」）。
  → ROTATE_MODE=1 时启用轮换池：一个 NapCat 进程轮流快速登录多个 QQ，取码/续期后立即注销，
    同一时间只在线一个 QQ，绝不互相挤下线；快速登录凭证保留在本地，下次直接快速登录。
仅用标准库（兼容 Python 3.6）。
"""
import base64
import hashlib
import json
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler
try:
    from http.server import ThreadingHTTPServer
except ImportError:  # Python 3.6
    import socketserver
    from http.server import HTTPServer

    class ThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
        daemon_threads = True

CONF_PATH = os.environ.get(
    "HYRZ_QQLOGIN_CONF",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "qqlogin.env"),
)


def load_conf(path=CONF_PATH):
    conf = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            conf[k.strip()] = v.strip().strip('"').strip("'")
    return conf


CFG = load_conf()
# 同一台机器可以运行多个相互隔离的 NapCat 实例（每个 QQ 号常驻一个客户端，互不挤下线）。
# 默认值保持与原单实例部署完全兼容；第二实例通过 qqlogin.env 覆盖以下键。
QQ_HOME = CFG.get("QQ_HOME", "/opt/napcat").rstrip("/")
WEBUI_PORT = str(CFG.get("WEBUI_PORT", "6099") or "6099")
QQ_CONTAINER = CFG.get("QQ_CONTAINER", "hyrz-qq") or "hyrz-qq"
# 重启 QQ/NapCat 的命令：默认沿用 docker（容器部署）；原生进程部署在
# qqlogin.env 里配置 QQ_RESTART_CMD 指向本机重启脚本，不再依赖 docker。
QQ_RESTART_CMD = CFG.get("QQ_RESTART_CMD", "").strip()
# 监听地址：默认 0.0.0.0（容器/内网）；本机沙盒建议 127.0.0.1（由 nginx 反代对外）。
BIND_HOST = CFG.get("BIND_HOST", "0.0.0.0").strip() or "0.0.0.0"
WEBUI = "http://127.0.0.1:%s/api" % WEBUI_PORT
PLUGIN = "http://127.0.0.1:%s/plugin/qq-miniapp-openauth/api" % WEBUI_PORT
RENEW_UINS = set(x for x in re.split(r"[,\s]+", CFG.get("RENEW_UINS", "").strip()) if x)
RENEW_EXCLUDE_UINS = set(x for x in re.split(r"[,\s]+", CFG.get("RENEW_EXCLUDE_UINS", "").strip()) if x)
AMS_LOGIN = "https://ams.game.qq.com/ams/userLoginSvr"
# 小程序运行时配置里的两个 QQ appid：QQ 渠道小程序 appid、QQ 互联 appid（微信内「QQ登录」走的就是它）
APPID_QQ = "1112027241"
APPID_QC = "1104307008"
# 保持 QQ 在线并自动续期（默认开）；设 KEEP_QQ_ONLINE=0 恢复「扫码后立即注销」
KEEP_QQ_ONLINE = (CFG.get("KEEP_QQ_ONLINE", "1") != "0")
# 轮换池模式：每个 QQ 取码/续期后立即注销，保留快速登录凭证，下一个号再上线。
# 扫码会话取到登录态后也会先注销，不再保持 QQ 在线。
ROTATE_MODE = (CFG.get("ROTATE_MODE", "0") == "1")
SESSION_KEEP_ONLINE = KEEP_QQ_ONLINE and not ROTATE_MODE
RENEW_INTERVAL = max(60, int(CFG.get("RENEW_INTERVAL", "1200") or 1200))
RENEW_ATTEMPTS = max(1, int(CFG.get("RENEW_ATTEMPTS", "3") or 3))
RENEW_BACKOFF = max(0.0, float(CFG.get("RENEW_BACKOFF", "120") or 120))
RENEW_ALERT_COOLDOWN = max(0, int(CFG.get("RENEW_ALERT_COOLDOWN", "3600") or 0))
# 常驻在线模式（ROTATE_MODE=0）掉线守护：renew_loop 每隔 RENEW_INTERVAL 顺带检查 QQ 是否在线，
# 掉线时先用快速登录恢复；快速登录报凭证失效（被踢/安全风控）时先重启 NapCat 再重试一次，
# 仍失败才判定需要重新扫码。0 关闭掉线自动恢复。
KEEPALIVE_RETRY = max(0, int(CFG.get("KEEPALIVE_RETRY", "1") or 0))
# NapCat 刚启动时 WebUI 已可用，但 QQ 的快速登录列表可能还没填充完。
# 列表暂时缺少目标 QQ 时最多等待这么多秒，避免把启动竞态误判为凭证失效。
QUICK_LIST_WAIT = max(0, int(CFG.get("QUICK_LIST_WAIT", "20") or 20))
# 轮换模式：快速登录报凭证失效时，重启 NapCat 后再重试一次快速登录（0 关闭）。
ROTATE_RELOGIN_RETRY = max(0, int(CFG.get("ROTATE_RELOGIN_RETRY", "1") or 0))
LAST_RENEW = {"at": 0, "ok": False, "detail": "尚未执行", "target_uin": "", "attempts": 0,
              "renewed": 0, "skipped": 0, "failed": 0, "rescan_targets": []}
_renew_lock = threading.Lock()
_alert_state = {}
_rescan_notified = set()

# AMS 签到活动（查角色用）
AMS_BASE = "https://x8m8.ams.game.qq.com/ams/ame/amesvr"
AMS_ACTIVITY_ID = "576370"
AMS_EAS = ("eas_url=http%3A%2F%2Fwechatmini.qq.com%2F-%2F-%2F"
           "&eas_refer=http%3A%2F%2Fwechatmini.qq.com%2F-%2F-%2F&e_code=0")
AMS_UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/120.0.0.0 Mobile Safari/537.36")
I_FLOW_BIND = "1143990"       # getBind：已绑定角色（qqmini/qq 渠道唯一可用）
I_FLOW_RECENT = "1143943"     # getRecentLoginArea：最近登录角色（qc 渠道）


def log(msg):
    print(time.strftime("%m-%d %H:%M:%S"), "[qqlogin]", msg, flush=True)


def http_json(url, data=None, token=None, headers=None, timeout=20):
    h = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
    if headers:
        h.update(headers)
    if token:
        h["Authorization"] = "Bearer " + token
    body = None if data is None else json.dumps(data).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=h, method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except ValueError:
        return {"_raw": raw[:500]}


# ---------------- AMS 查角色 ----------------
def _ams_cookie(c):
    """AMS 请求 Cookie（字段顺序逆向自小程序：qqmini 渠道与 qc 不同）。"""
    if c.get("acctype") != "qqmini":
        return ("openid=%s; acctype=%s; appid=%s; access_token=%s"
                % (c["openid"], c.get("acctype", "qc"), c.get("appid", ""), c["access_token"]))
    return ("openid=%s; acctype=qqmini; appid=%s; ieg_ams_session_token=%s; ieg_ams_token=%s; "
            "ieg_ams_token_time=%s"
            % (c["openid"], c.get("appid", ""), c["access_token"],
               c.get("ieg_ams_token", ""), c.get("ieg_ams_token_time", "")))


def ams_flow(c, flow_id):
    """调一次 AMS iFlowId，返回 (modRet_jData_dict, raw)。异常返回 ({}, {"_err": ...})。"""
    url = (AMS_BASE + "?ameVersion=0.3&sServiceType=hyrz&iActivityId=%s&game=hyrz&%s"
           % (AMS_ACTIVITY_ID, AMS_EAS))
    body = ("iActivityId=%s&iFlowId=%s&sOpenid=%s&openId=%s&g_tk=%s"
            % (AMS_ACTIVITY_ID, flow_id, c["openid"], c["openid"], c.get("g_tk") or 1842395457))
    req = urllib.request.Request(url, data=body.encode("utf-8"), headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": AMS_UA,
        "Cookie": _ams_cookie(c),
    }, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as e:
        return {}, {"_err": repr(e)}
    mr = (raw.get("modRet") or {}) if isinstance(raw, dict) else {}
    jd = mr.get("jData")
    return (jd if isinstance(jd, dict) else {}), raw


def fetch_roles(c):
    """查该登录态下的游戏角色。qqmini/qq 渠道用 getBind（1143990），空则回退 getRecentLoginArea。
    返回 (roles, raw)；roles=[{roleId,roleName,level,area,platId,partition}]。"""
    jd, raw = ams_flow(c, I_FLOW_BIND)
    d = (jd.get("data") or {}) if isinstance(jd.get("data"), dict) else {}
    roles = []
    if str(d.get("FroleId") or "").strip():
        roles.append({"roleId": str(d.get("FroleId", "")),
                      "roleName": urllib.parse.unquote(str(d.get("FroleName", ""))),
                      "level": str(d.get("FroleLevel", "")),
                      "area": str(d.get("Farea", "")),
                      "platId": str(d.get("FplatId", "")),
                      "partition": str(d.get("FPartition", "") or d.get("FareaName", ""))})
    if not roles:
        jd2, raw2 = ams_flow(c, I_FLOW_RECENT)
        for r in (jd2.get("recentRoleList") or []):
            roles.append({"roleId": str(r.get("Gid", "")),
                          "roleName": urllib.parse.unquote(str(r.get("CharacName", ""))),
                          "level": str(r.get("Level", "")),
                          "area": str(r.get("AreaId", "")),
                          "platId": str(r.get("PlatId", "")),
                          "partition": str(r.get("Partition", ""))})
        if roles:
            raw = raw2
        elif not jd:
            raw = raw2 or raw
    roles = [r for r in roles if r["roleId"]]
    return roles, raw


# ---------------- NapCat WebUI ----------------
_cred_lock = threading.Lock()
_cred = ""
CRED_FILE = os.path.join(QQ_HOME, ".webui_cred")


def _load_cred():
    global _cred
    with _cred_lock:
        if _cred:
            return _cred
        try:
            with open(CRED_FILE) as f:
                _cred = f.read().strip()
        except Exception:
            _cred = ""
        return _cred


def _save_cred(cred):
    global _cred
    with _cred_lock:
        _cred = cred
        try:
            fd = os.open(CRED_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.write(fd, cred.encode("ascii"))
            os.close(fd)
        except Exception:
            pass


def webui(action, params=None):
    """NapCat WebUI 调用。凭证落盘共享（重启服务不重复登录，避免触发 loginRate 限流），失效自动重登。"""
    params = params or {}
    for attempt in (0, 1):
        cred = _load_cred()
        if not cred:
            h = hashlib.sha256((CFG["WEBUI_TOKEN"] + ".napcat").encode()).hexdigest()
            for i in range(4):
                payload = http_json(WEBUI + "/auth/login", {"hash": h})
                if str(payload.get("message", "")).lower().find("rate limit") >= 0:
                    time.sleep(15)
                    continue
                break
            cred = (payload.get("data") or {}).get("Credential", "")
            if not cred:
                raise RuntimeError("WebUI 登录失败: %s" % json.dumps(payload, ensure_ascii=False)[:300])
            _save_cred(cred)
        try:
            payload = http_json(WEBUI + action, params, token=cred)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and attempt == 0:
                _save_cred("")
                continue
            msg = ""
            try:
                raw = e.read().decode("utf-8", "replace")
                body = json.loads(raw) if raw else {}
                if isinstance(body, dict):
                    msg = body.get("message") or body.get("msg") or body.get("error") or ""
            except Exception:
                pass
            raise RuntimeError("WebUI %s HTTP %s%s" %
                               (action, e.code, ("：" + _safe_err(msg, 240)) if msg else ""))
        if payload.get("code") not in (None, 0):
            if attempt == 0 and re.search(r"登录态|凭证|认证|unauthori|credential|token", str(payload.get("message")), re.I):
                _save_cred("")
                continue
            raise RuntimeError("WebUI %s: %s" % (action, _safe_err(payload.get("message"), 300)))
        return payload.get("data")
    raise RuntimeError("WebUI 重试失败")


DEBUG_CRED_FILE = os.path.join(QQ_HOME, ".last_cred.json")


def _save_debug_cred(c):
    """最近一次登录态落盘（600），供接口联调；不含 QQ 号。"""
    try:
        old = {}
        try:
            old = json.load(open(DEBUG_CRED_FILE))
        except Exception:
            pass
        old[c["acctype"]] = c
        fd = os.open(DEBUG_CRED_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, json.dumps(old, ensure_ascii=False).encode("utf-8"))
        os.close(fd)
    except Exception as e:
        log("save debug cred error %r" % e)


def parse_ams_login(j, appid):
    """AMS qqCodeToSession 响应 → (cred, err)。
    userLoginSvr 的字段在顶层（无 rawData 包裹）；兼容 rawData 包裹形式。"""
    raw = j.get("rawData") if isinstance(j, dict) and isinstance(j.get("rawData"), dict) else j
    raw = raw if isinstance(raw, dict) else {}
    openid = str(raw.get("openid") or "")
    token = str(raw.get("accessToken") or raw.get("access_token") or raw.get("ieg_ams_session_token") or "")
    if not str(raw.get("iRet", 0)) in ("0", "0.0"):
        return None, "iRet=%s %s" % (raw.get("iRet"), raw.get("sMsg"))
    if not (openid and token):
        return None, "missing openid/token keys=%s" % sorted(raw.keys())
    if appid == APPID_QQ:
        # QQ 小程序登录态：AMS 下发 ieg_ams_* 令牌（无 access_token），acctype 记为 qqmini
        c = {"openid": openid, "access_token": token, "acctype": "qqmini", "appid": appid}
        for k in ("ieg_ams_token", "ieg_ams_token_time", "ieg_ams_token_v2", "unionid"):
            if raw.get(k) not in (None, ""):
                c[k] = str(raw[k])
    else:
        c = {"openid": openid, "access_token": token, "acctype": "qc", "appid": appid}
    return c, None


def plugin(path, data=None, method="POST"):
    try:
        return http_json(PLUGIN + path, data if data is not None else ({} if method == "POST" else None),
                         token=CFG["PLUGIN_TOKEN"])
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            return {"ok": False, "error": "HTTP %s" % e.code}


def qq_logged_in():
    """返回 {online: bool, uin, nick, raw}。"""
    d = webui("/QQLogin/CheckLoginStatus")
    s = json.dumps(d, ensure_ascii=False)
    online = d.get("isLogin") is True if isinstance(d, dict) else False
    info = {"online": online, "uin": "", "nick": "", "raw": s[:400]}
    if online:
        try:
            u = webui("/QQLogin/GetQQLoginInfo")
            info["uin"] = str(u.get("uin") or "")
            info["nick"] = str(u.get("nickname") or "")
        except Exception as e:
            info["raw"] += " | info err %r" % e
    return info


# ---------------- QQ 在线静默续期 ----------------
def _backend_url(path):
    return CFG["BACKEND_URL"].rstrip("/") + path


def _norm_uin(value):
    """与后台一致：QQ UIN 只接受 5~12 位纯数字，不静默提取。"""
    s = str(value or "").strip()
    return s if re.fullmatch(r"\d{5,12}", s) else ""


def _online_check(target_uin):
    """核对当前在线的确实是目标 QQ，而不只是“有某个 QQ 在线”。返回 (ok, reason)。"""
    target = _norm_uin(target_uin)
    if not target:
        return False, "目标 QQ UIN 无效"
    try:
        info = qq_logged_in()
    except Exception as e:
        return False, "查询 QQ 在线状态异常（%s）" % type(e).__name__
    if not info.get("online"):
        return False, "QQ 当前离线"
    actual = _norm_uin(info.get("uin"))
    if not actual:
        return False, "无法读取当前在线 QQ 号"
    if actual != target:
        return False, "当前在线 QQ %s 与目标 %s 不一致" % (actual, target)
    return True, ""


def quick_login(uin):
    """用 NapCat 保存的快速登录凭证把「指定」QQ 上线。返回 (ok, msg)。

    重启后 WebUI 可能先于 QQ 的快速登录列表就绪：此时 GetQuickLoginList 返回 []，
    紧接着（约 1 秒内）才出现目标 QQ。列表暂缺目标时在 QUICK_LIST_WAIT 内轮询等待，
    超时仍无目标才判定「不在快速登录列表」，避免误报凭证失效、触发无谓的重新扫码。
    """
    target = _norm_uin(uin)
    if not target:
        return False, "目标 QQ UIN 无效"
    deadline = time.time() + QUICK_LIST_WAIT
    while True:
        try:
            saved = quick_uins(strict=True)
        except Exception as e:
            return False, "读取快速登录列表失败：%s" % _safe_err(str(e), 220)
        if target in saved:
            break
        if time.time() >= deadline:
            return False, "目标 QQ %s 不在快速登录列表" % target
        time.sleep(2)
    try:
        webui("/QQLogin/SetQuickLogin", {"uin": target})
    except Exception as e:
        return False, "快速登录 SetQuickLogin 请求失败：%s" % _safe_err(str(e), 240)
    actual = ""
    for _ in range(15):
        time.sleep(2)
        try:
            info = qq_logged_in()
            if info.get("online"):
                actual = _norm_uin(info.get("uin"))
                if actual == target:
                    return True, "目标 QQ 已上线"
        except Exception:
            pass
    if actual and actual != target:
        return False, "SetQuickLogin 后上线的是 QQ %s，与目标 %s 不一致" % (actual, target)
    return False, "SetQuickLogin 后目标 QQ %s 未上线" % target


def quick_uins(strict=False):
    """NapCat 保存的快速登录 QQ 列表（规范化为纯数字 UIN，去重）。

    strict=True 时列表读取失败会抛异常，供 quick_login 区分「WebUI 暂时读不到」
    与「确实不在快速登录列表」，避免把临时故障误判为必须重新扫码。
    """
    try:
        lst = webui("/QQLogin/GetQuickLoginList") or []
    except Exception as e:
        log("quick list err %s: %s" % (type(e).__name__, _safe_err(str(e))))
        if strict:
            raise
        return []
    if isinstance(lst, dict):
        lst = lst.get("list") or lst.get("uins") or []
    out = []
    for x in lst:
        if isinstance(x, dict):
            x = x.get("uin") or x.get("Uin") or ""
        u = _norm_uin(x)
        if u and u not in out:
            out.append(u)
    return out


def _quick_retry_after_restart(target, msg, prev_uin=""):
    """快速登录报凭证失效/不在列表时，重启一次 NapCat 清理本地登录态后再试一次。
    返回 (ok, msg)。重启后快速登录成功则 ok=True；否则原样返回第一次的错误信息，
    由调用方按原规则判定是否「需要重新扫码」（重启只排除本地状态问题，不放宽判定）。"""
    first = str(msg or "")
    log("快速登录失败（%s），重启 %s 后重试一次" % (_safe_err(first, 120), QQ_CONTAINER))
    if not restart_qq("quick login retry after: " + _safe_err(first, 80)):
        return False, first
    ok, m2 = quick_login(target)
    if not ok:
        log("重启后快速登录仍失败：%s" % _safe_err(m2, 160))
        return False, first
    for _ in range(15):
        try:
            if plugin("/status", method="GET").get("ready"):
                break
        except Exception:
            pass
        time.sleep(2)
    ok2, why = _online_check(target)
    if not ok2:
        return False, first
    return True, "重启 %s 后快速登录成功" % QQ_CONTAINER


def _session_active():
    """是否有扫码会话正在取码/等扫码/选角色/入库（此时掉线守护不抢登、不重启 NapCat）。"""
    now = time.time()
    with SESS_LOCK:
        for s in SESSIONS.values():
            if s.state in ("starting", "waiting", "scanned", "logging_in", "loading_roles",
                           "choosing", "ingesting") and now - s.created < 2400:
                return True
    return False


def keepalive_once():
    """常驻在线模式的掉线守护：目标 QQ 掉线时用快速登录拉回在线。
    不调用续期接口；只有快速登录明确报凭证失效、且重启 NapCat 重试仍失败时
    才返回 rescan_required=True 交给 renew_loop 走原有告警/标记流程。"""
    targets = sorted(RENEW_UINS) if RENEW_UINS else []
    if len(targets) != 1:
        return {"ok": True, "detail": "未配置唯一的 RENEW_UINS，跳过掉线检查", "rescan_required": False}
    target = targets[0]
    if _session_active():
        return {"ok": True, "detail": "有扫码会话进行中，跳过掉线检查", "rescan_required": False}
    try:
        info = qq_logged_in()
    except Exception as e:
        return {"ok": False, "detail": "查询 QQ 在线状态异常（%s）" % type(e).__name__, "rescan_required": False}
    if info.get("online") and _norm_uin(info.get("uin")) == target:
        _rescan_notified.discard(target)
        return {"ok": True, "detail": "QQ %s 在线" % target, "rescan_required": False}
    if info.get("online"):
        # 在线的是别的 QQ（扫码会话/人工操作），不抢登
        return {"ok": True, "detail": "当前在线 QQ %s 不是本实例目标 %s，跳过"
                % (_norm_uin(info.get("uin")) or "未知", target), "rescan_required": False}
    if target in _rescan_notified:
        # 已通知「需要重新扫码」：不再每轮重启/重试（会打断用户扫码），等重新扫码上线后自动恢复守护。
        return {"ok": True, "detail": "QQ %s 掉线，已通知需要重新扫码，等待扫码恢复" % target,
                "rescan_required": False}
    log("keepalive: QQ %s 掉线，尝试快速登录恢复" % target)
    try:
        ok, msg = quick_login(target)
    except Exception as e:
        ok, msg = False, "快速登录异常（%s）" % type(e).__name__
    if not ok:
        if not _quick_credential_invalid(msg):
            log("keepalive: 快速登录失败（非凭证失效）：%s" % _safe_err(msg, 200))
            return {"ok": False, "detail": "掉线后快速登录失败：" + _safe_err(msg, 300),
                    "rescan_required": False}
        if KEEPALIVE_RETRY:
            ok, msg = _quick_retry_after_restart(target, msg)
        if not ok:
            log("keepalive: 重启后快速登录仍失败，判定快速登录凭证失效：%s" % _safe_err(msg, 200))
            return {"ok": False, "detail": "掉线后快速登录失败：" + _safe_err(msg, 300),
                    "rescan_required": True}
    for _ in range(15):
        try:
            if plugin("/status", method="GET").get("ready"):
                break
        except Exception:
            pass
        time.sleep(2)
    ok2, why = _online_check(target)
    if not ok2:
        return {"ok": False, "detail": "掉线恢复后核对失败：" + why, "rescan_required": False}
    log("keepalive: QQ %s 已用快速登录恢复在线" % target)
    return {"ok": True, "detail": "QQ %s 掉线后已快速登录恢复在线" % target, "rescan_required": False}


def switch_qq(uin):
    """切到指定 QQ：在线的不是目标时先注销，等 WebUI 就绪后用快速登录上线。

    最后必须核对当前在线 UIN == 目标 UIN；任何一步失败都不允许继续取码。
    已注销的原在线 QQ 若切换/核对失败，会尽力把原 QQ 用快速登录恢复上线。
    「回滚」只用于恢复轮换前的服务状态，不代表目标 QQ 续期成功或凭证已恢复。
    """
    target = _norm_uin(uin)
    if not target:
        return False, "目标 QQ UIN 无效"
    try:
        info = qq_logged_in()
    except Exception as e:
        return False, "查询 QQ 在线状态异常（%s）" % type(e).__name__
    prev_uin = _norm_uin(info.get("uin")) if info.get("online") else ""
    if prev_uin == target:
        return True, "目标 QQ 已在线"
    rollback_note = ""

    def rollback_on_failure(msg):
        nonlocal rollback_note
        if prev_uin and prev_uin != target:
            rollback_note = _rollback_quick_login(prev_uin, target)
            if rollback_note:
                msg = msg + "；回滚：" + rollback_note
        return False, msg

    if info.get("online"):
        try:
            r = qq_logout()
            log("switch_qq: 已注销当前 QQ，准备切换目标 %s" % target)
        except Exception as e:
            log("switch_qq 注销异常 %s" % type(e).__name__)
            return False, "注销当前 QQ 失败：%s" % _safe_err(str(e), 220)
        _save_cred("")
        wait_webui_ready(90)
        # 注销后若仍在线（尤其仍是别的 QQ），不要抢登；交回外层退避重试。
        try:
            after = qq_logged_in()
        except Exception as e:
            return False, "注销后查询状态异常：%s" % _safe_err(str(e), 220)
        if after.get("online"):
            actual = _norm_uin(after.get("uin")) or "未知"
            if actual == target:
                return True, "切换后目标 QQ 已在线"
            if actual != prev_uin:
                # 插件报告失败或重启未生效时，当前可能仍是原 QQ（无需回滚），也可能是第三个 QQ。
                return rollback_on_failure(
                    "注销后当前仍在线 QQ %s，未进入快速登录（%s）" %
                    (actual, _safe_err(str(r), 100)))
            return False, "注销后当前仍在线 QQ %s，未进入快速登录" % actual
    ok, m = quick_login(target)
    if not ok and ROTATE_RELOGIN_RETRY and _quick_credential_invalid(m):
        # 本地登录态/客户端状态异常也可能表现为凭证失效：重启 NapCat 重试一次，
        # 仍失败才保留第一次的错误交给上层判定「需要重新扫码」。
        ok, m = _quick_retry_after_restart(target, m, prev_uin)
    if not ok:
        log("switch_qq: 目标 %s 快速登录失败，准备回滚原在线 %s：%s" %
            (target, prev_uin or "-", m[:160]))
        return rollback_on_failure(m)
    for _ in range(15):
        try:
            st = plugin("/status", method="GET")
            if st.get("ready"):
                break
        except Exception:
            pass
        time.sleep(2)
    ok, why = _online_check(target)
    if not ok:
        return rollback_on_failure("登录后核对失败：" + why)
    return True, "目标 QQ 已上线且插件就绪"


def _rollback_quick_login(prev_uin, target):
    """切换失败后把轮换前在线且已注销的 QQ 静默恢复上线，返回可审计的简短结果。"""
    prev = _norm_uin(prev_uin)
    target = _norm_uin(target)
    if not prev or prev == target:
        return ""
    try:
        cur = qq_logged_in()
    except Exception as e:
        return "回滚原在线 QQ %s 失败：查询当前状态异常（%s）" % (
            prev, _safe_err(str(e), 160))
    if cur.get("online") and _norm_uin(cur.get("uin")) == prev:
        return "原在线 QQ %s 仍在线，无需回滚" % prev
    if cur.get("online"):
        # 目标或其它 QQ 占用登录位：先注销，再快速登录原 QQ。
        try:
            qq_logout()
        except Exception as e:
            return "回滚原在线 QQ %s 失败：无法注销当前 QQ（%s）" % (
                prev, _safe_err(str(e), 160))
        _save_cred("")
        wait_webui_ready(90)
        try:
            after = qq_logged_in()
        except Exception as e:
            return "回滚原在线 QQ %s 失败：注销后查询状态异常（%s）" % (
                prev, _safe_err(str(e), 160))
        if after.get("online"):
            actual = _norm_uin(after.get("uin")) or "未知"
            if actual == prev:
                return "已恢复原在线 QQ %s" % prev
            return "回滚原在线 QQ %s 失败：注销后仍在线 QQ %s" % (prev, actual)
    ok, m = quick_login(prev)
    if not ok:
        return "回滚原在线 QQ %s 失败：%s" % (prev, _safe_err(m, 220))
    for _ in range(15):
        try:
            if plugin("/status", method="GET").get("ready"):
                break
        except Exception:
            pass
        time.sleep(2)
    ok, why = _online_check(prev)
    if not ok:
        return "回滚原在线 QQ %s 后核对失败：%s" % (prev, _safe_err(why, 160))
    return "已恢复原在线 QQ %s" % prev


def _quick_credential_invalid(message):
    """区分「本地 QQ 快速登录凭证失效，需要重新扫码」与临时网络/插件故障。"""
    primary = str(message or "").split("；回滚", 1)[0]
    # 列表/状态读取本身失败属于临时可达性或 WebUI 认证问题，不能据此注销或要求扫码；
    # 只有查询成功后明确判定目标不在列表，或 SetQuickLogin 明确报凭证失效才算。
    if primary.startswith("读取快速登录列表失败"):
        return False
    return bool(re.search(
        r"登录态已失效|请重新登录|快速登录.*(?:失效|过期|无效)|"
        r"不在快速登录列表|Login\s*state.*(?:expired|invalid)|"
        r"re-?login|quick.?login.*(?:expired|invalid)",
        primary, re.I))


def _safe_err(value, limit=180):
    """日志/状态里的远端错误文本：折叠换行并抹掉疑似凭证字段。"""
    s = re.sub(r"(?i)\b(access_token|refresh_token|openid|js_code|code|token)\s*[=:]\s*[^\s&,;\"']+",
               r"\1=***", str(value or ""))
    return re.sub(r"\s+", " ", s).strip()[:limit]


def _set_last(target="", ok=False, detail="", attempts=0, renewed=0, skipped=0, failed=0,
              rescan_targets=None):
    LAST_RENEW.update({"at": int(time.time()), "ok": bool(ok), "detail": detail,
                       "target_uin": target, "attempts": int(attempts),
                       "renewed": int(renewed), "skipped": int(skipped), "failed": int(failed),
                       "rescan_targets": list(rescan_targets or [])})
    return dict(LAST_RENEW)


def renew_needed(force=False):
    """问后台要「需要续期的账号列表」：每项含 id 与所属 qq_uin。返回 (accounts, err)。"""
    try:
        j = http_json(_backend_url("/api/accounts/renew_need") + ("?force=1" if force else ""),
                      headers={"X-Ingest-Key": CFG["INGEST_KEY"]}, timeout=20)
    except Exception as e:
        return None, "renew_need 请求失败（%s）" % type(e).__name__
    if not isinstance(j, dict) or j.get("ok") is not True:
        msg = ""
        if isinstance(j, dict):
            msg = _safe_err(j.get("detail") or j.get("error") or "")
        return None, "renew_need 被后台拒绝" + (("：" + msg) if msg else "")
    raw_accounts = j.get("accounts")
    if not isinstance(raw_accounts, list):
        return None, "renew_need 回执缺少 accounts 列表"
    out, seen = [], set()
    for x in raw_accounts:
        if not isinstance(x, dict):
            return None, "renew_need 回执含无效账号项"
        try:
            aid = int(x.get("id"))
        except (TypeError, ValueError):
            return None, "renew_need 回执含无效账号编号"
        if aid <= 0 or aid in seen:
            if aid <= 0:
                return None, "renew_need 回执含无效账号编号"
            continue
        seen.add(aid)
        out.append({"id": aid, "qq_uin": _norm_uin(x.get("qq_uin")),
                    "roleId": str(x.get("roleId") or ""),
                    "login_invalid": bool(x.get("login_invalid")),
                    "age_hours": x.get("age_hours")})
    return out, None


def _receipt_ids(res, key):
    arr = res.get(key)
    if not isinstance(arr, list):
        return None
    out = []
    for x in arr:
        if not isinstance(x, dict):
            return None
        try:
            aid = int(x.get("id"))
        except (TypeError, ValueError):
            return None
        if aid <= 0:
            return None
        out.append(aid)
    return out


def renew_once(target_uin, account_ids, force=False):
    """单次续期尝试（调用方保证当前在线 QQ == target_uin，并在成功后负责核对回执）。

    QQ 在线 → 插件取新 code → AMS 换登录态 → 后台 ingest。
    载荷必须带 qq_uin + renew_account_ids，后台逐账号核对 UIN/openid 指纹/目标角色；
    本函数再核对回执覆盖本次全部请求账号，绝不把“返回了别的角色”当成功。
    """
    target = _norm_uin(target_uin)
    ids = []
    for raw in list(account_ids or []):
        try:
            aid = int(raw)
        except (TypeError, ValueError):
            aid = 0
        if aid > 0 and aid not in ids:
            ids.append(aid)
    if not target or not ids:
        return _set_last(target, False, "续期调用缺少有效的目标 QQ 或账号列表")
    ok, why = _online_check(target)
    if not ok:
        return _set_last(target, False, "上线核对失败：" + why)
    try:
        info = qq_logged_in()
        st = plugin("/status", method="GET")
        if not isinstance(st, dict) or not st.get("ready"):
            return _set_last(target, False, "QQ 在线但小程序插件未就绪")
    except Exception as e:
        return _set_last(target, False, "读取登录状态/插件状态失败（%s）" % type(e).__name__)
    r = None
    plugin_err = ""
    for interactive in (False, True, False, True):
        try:
            r = plugin("/miniapp", {"appId": APPID_QQ, "operation": "loginWithAppId",
                                    "interactive": interactive})
        except Exception as e:
            r = None
            plugin_err = "插件调用异常（%s）" % type(e).__name__
        if isinstance(r, dict) and r.get("ok") and r.get("code"):
            break
        if isinstance(r, dict):
            plugin_err = _safe_err(r.get("error") or r.get("message") or "")
        time.sleep(2)
    code = (r or {}).get("code") or "" if isinstance(r, dict) else ""
    if not code:
        return _set_last(target, False, "取授权码失败" + (("：" + plugin_err) if plugin_err else ""))
    # 取码与换票之间再次核对在线 QQ，避免 NapCat 在途中切号把票写到别的账号。
    ok, why = _online_check(target)
    if not ok:
        return _set_last(target, False, "取码后上线核对失败：" + why)
    q = urllib.parse.urlencode({"a": "qqCodeToSession", "appid": APPID_QQ, "js_code": code})
    try:
        j = http_json(AMS_LOGIN + "?" + q)
    except Exception as e:
        return _set_last(target, False, "AMS 换取异常（%s）" % type(e).__name__)
    c, perr = parse_ams_login(j, APPID_QQ)
    if perr or not c:
        return _set_last(target, False, "AMS 换取失败：" + _safe_err(perr or "回执无凭证"))
    try:
        payload = dict(c)
        payload.update({"renew": True, "qq_uin": target, "renew_account_ids": ids, "force": bool(force),
                        "remark": ("QQ" + str(info.get("nick") or "")) if info.get("nick")
                        else ("QQ" + target)})
        res = http_json(_backend_url("/api/accounts/ingest"), payload,
                        headers={"X-Ingest-Key": CFG["INGEST_KEY"]}, timeout=60)
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read().decode("utf-8", "replace"))
            msg = _safe_err(data.get("detail") or data.get("error") or "") if isinstance(data, dict) else ""
        except Exception:
            msg = ""
        return _set_last(target, False, "后台 ingest HTTP %s%s" % (e.code, ("：" + msg) if msg else ""))
    except Exception as e:
        return _set_last(target, False, "后台 ingest 传输异常（%s）" % type(e).__name__)
    if not isinstance(res, dict):
        return _set_last(target, False, "后台 ingest 回执格式无效")
    ok_ids = _receipt_ids(res, "renewed")
    skip_ids = _receipt_ids(res, "skipped")
    fail_ids = _receipt_ids(res, "failed")
    if ok_ids is None or skip_ids is None or fail_ids is None:
        return _set_last(target, False, "后台续期回执缺少账号级确认明细")
    covered = ok_ids + skip_ids + fail_ids
    if str(res.get("qq_uin") or "") != target:
        return _set_last(target, False, "后台回执 QQ 与目标不一致，拒绝确认")
    if sorted(covered) != sorted(ids):
        return _set_last(target, False, "后台回执未逐项覆盖请求账号，拒绝确认")
    if res.get("ok") is not True or fail_ids:
        reasons = []
        for x in res.get("failed") or []:
            if isinstance(x, dict):
                reasons.append("#%s %s" % (x.get("id"), _safe_err(x.get("reason") or "", 60)))
        detail = "后台续期失败：" + ("；".join(reasons)[:300] or "回执 ok=false")
        return _set_last(target, False, detail, renewed=len(ok_ids), skipped=len(skip_ids),
                         failed=len(fail_ids))
    detail = "目标 QQ %s：已续期 %d 个账号，仍新鲜跳过 %d 个" % (target, len(ok_ids), len(skip_ids))
    return _set_last(target, True, detail, renewed=len(ok_ids), skipped=len(skip_ids), failed=0)


def _send_alert(uin, account_ids, detail, attempts, rescan_required=False):
    """重试耗尽后通知后台落日志/审计（有冷却，避免每个周期重复轰炸）。"""
    uin = _norm_uin(uin)
    key = uin or "unmapped"
    now = time.time()
    # 「需要重新扫码」必须送达后台落持久状态，以保证该账号真正退出后续 renew_need；
    # 送达成功后它已从待办移除，因此这里不受普通失败告警冷却影响，也不会每轮重复。
    if (not rescan_required and RENEW_ALERT_COOLDOWN
            and now - float(_alert_state.get(key) or 0) < RENEW_ALERT_COOLDOWN):
        log("renew alert 冷却中：QQ %s，跳过重复告警" % (uin or "未绑定"))
        return False
    payload = {"qq_uin": uin, "account_ids": [int(x) for x in account_ids],
               "detail": _safe_err(detail, 400), "attempts": int(attempts),
               "rescan_required": bool(rescan_required)}
    try:
        res = http_json(_backend_url("/api/accounts/renew_alert"), payload,
                        headers={"X-Ingest-Key": CFG["INGEST_KEY"]}, timeout=30)
        ok = isinstance(res, dict) and res.get("ok") is True
    except Exception as e:
        log("renew alert 发送失败（QQ %s）：%s" % (uin or "未绑定", type(e).__name__))
        return False
    if ok:
        _alert_state[key] = now
        log("renew alert 已记录：QQ %s 账号=%s 尝试=%d 次%s" %
            (uin or "未绑定", ",".join(str(x) for x in account_ids) or "无", attempts,
             "，需重新扫码，已暂停该组自动续期" if rescan_required else ""))
    else:
        log("renew alert 被后台拒绝：QQ %s" % (uin or "未绑定"))
    return ok


def renew_cycle(force=False):
    """按账号归属 QQ 分组续期：仅切到该 QQ，再只续该 QQ 的账号；每组独立重试与告警。"""
    with _renew_lock:
        accounts, err = renew_needed(force=force)
        if err:
            _set_last("", False, err)
            log("renew_cycle: %s" % err)
            if ROTATE_MODE:
                rotate_logout("renew_needed error")
            return {"ok": False, "detail": err, "targets": 0, "success_targets": 0,
                    "failed_targets": 0, "accounts": 0}
        if RENEW_UINS:
            # 多实例：本进程只负责自己的 QQ 号，绝不碰另一个实例的账号/客户端。
            own = [a for a in accounts if a.get("qq_uin") in RENEW_UINS]
            skipped = [a["id"] for a in accounts if a.get("qq_uin") not in RENEW_UINS]
            if skipped:
                log("renew_cycle: 非本实例负责的待续账号已跳过=%s" %
                    ",".join("#%s" % x for x in skipped))
            accounts = own
        if RENEW_EXCLUDE_UINS:
            # 轮换池拆分：某些 QQ 归另一个 NapCat 实例负责，本进程连快速登录都不碰。
            skipped = [a["id"] for a in accounts if a.get("qq_uin") in RENEW_EXCLUDE_UINS]
            if skipped:
                log("renew_cycle: 归属其他实例的待续账号已跳过=%s" %
                    ",".join("#%s" % x for x in skipped))
            accounts = [a for a in accounts if a.get("qq_uin") not in RENEW_EXCLUDE_UINS]
        if not accounts:
            if ROTATE_MODE:
                rotate_logout("no due accounts")
            result = _set_last("", True, "暂无到期账号")
            result.update({"targets": 0, "success_targets": 0,
                           "failed_targets": 0, "accounts": 0})
            return result
        groups, order, unmapped = {}, [], []
        for a in accounts:
            u = a.get("qq_uin") or ""
            if not u:
                unmapped.append(a["id"])
                continue
            if u not in groups:
                groups[u] = []
                order.append(u)
            groups[u].append(a["id"])
        failed_targets = 0
        first_fail = ""
        if unmapped:
            failed_targets += 1
            first_fail = "账号 #%s 未绑定 QQ UIN" % ",".join(str(x) for x in unmapped)
            log("renew_cycle: %s，无法判断应切换哪个 QQ" % first_fail)
            _set_last("", False, first_fail, failed=len(unmapped))
            _send_alert("", unmapped, first_fail, 0)
        success_targets = 0
        last_attempts = 0
        rescan_targets = []
        for uin in order:
            ids = groups[uin]
            log("renew_cycle: 目标 QQ %s，待续账号=%s" % (uin, ",".join("#%s" % x for x in ids)))
            group_ok = False
            last_detail = ""
            rescan_required = False
            group_attempts = 0
            for attempt in range(1, RENEW_ATTEMPTS + 1):
                last_attempts = attempt
                group_attempts = attempt
                rescan_required = False
                _set_last(uin, False, "第 %d/%d 次尝试中" % (attempt, RENEW_ATTEMPTS), attempts=attempt)
                try:
                    sw_ok, sw_msg = switch_qq(uin)
                except Exception as e:
                    sw_ok, sw_msg = False, "切换 QQ 异常（%s）" % type(e).__name__
                if not sw_ok:
                    # 只有明确的本地快速登录凭证失效才停止重试并请后台标记「需要重新扫码」；
                    # 超时、HTTP 5xx、进程重启等临时错误仍按原退避策略重试和告警。
                    rescan_required = _quick_credential_invalid(sw_msg)
                    result = _set_last(uin, False, "上线失败：" + _safe_err(sw_msg, 400),
                                       attempts=attempt, failed=len(ids))
                else:
                    try:
                        result = renew_once(uin, ids, force=force)
                    except Exception as e:
                        result = _set_last(uin, False, "续期异常（%s）" % type(e).__name__,
                                           attempts=attempt, failed=len(ids))
                    if not result.get("ok"):
                        result["attempts"] = attempt
                        LAST_RENEW["attempts"] = attempt
                    result["detail"] = "第 %d/%d 次：%s" % (attempt, RENEW_ATTEMPTS,
                                                             result.get("detail") or "")
                    LAST_RENEW["detail"] = result["detail"]
                last_detail = result.get("detail") or ""
                if result.get("ok"):
                    group_ok = True
                    break
                log("renew_cycle: 目标 QQ %s 第 %d/%d 次失败：%s" %
                    (uin, attempt, RENEW_ATTEMPTS, _safe_err(last_detail, 240)))
                if rescan_required:
                    log("renew_cycle: QQ %s 快速登录凭证已失效，本组停止重试，等待重新扫码" % uin)
                    rescan_targets.append(uin)
                    break
                if attempt < RENEW_ATTEMPTS and RENEW_BACKOFF > 0:
                    time.sleep(RENEW_BACKOFF)
            if group_ok:
                success_targets += 1
                _alert_state.pop(uin, None)
                _rescan_notified.discard(uin)
            else:
                failed_targets += 1
                if not first_fail:
                    first_fail = "QQ %s：%s" % (uin, _safe_err(last_detail, 220))
                if _send_alert(uin, ids, last_detail, group_attempts,
                               rescan_required=rescan_required) and rescan_required:
                    _rescan_notified.add(uin)
            # 轮换池：本组成功或失败都释放登录位，再处理下一个 QQ，绝不把两个号同时留在线上。
            if ROTATE_MODE:
                rotate_logout("group %s done" % uin)
        detail = "本轮目标 %d 个：成功 %d，失败 %d" % (len(order) + (1 if unmapped else 0),
                                                    success_targets, failed_targets)
        if first_fail:
            detail += "；" + first_fail
        result = _set_last("", not failed_targets, detail, attempts=last_attempts,
                           renewed=success_targets, failed=failed_targets,
                           rescan_targets=rescan_targets)
        result.update({"targets": len(order) + (1 if unmapped else 0),
                       "success_targets": success_targets,
                       "failed_targets": failed_targets, "accounts": len(accounts),
                       "rescan_targets": list(rescan_targets)})
        if ROTATE_MODE:
            rotate_logout("cycle end")
        return result


def renew_loop():
    log("renew loop start interval=%ss attempts=%d backoff=%ss keep_online=%s rotate=%s "
        "keepalive_retry=%s rotate_relogin_retry=%s" %
        (RENEW_INTERVAL, RENEW_ATTEMPTS, RENEW_BACKOFF, KEEP_QQ_ONLINE, ROTATE_MODE,
         KEEPALIVE_RETRY, ROTATE_RELOGIN_RETRY))
    time.sleep(20)
    while True:
        try:
            if SESSION_KEEP_ONLINE:
                try:
                    ka = keepalive_once()
                except Exception as e:
                    ka = {"ok": False, "detail": "掉线守护异常（%s）" % type(e).__name__,
                          "rescan_required": False}
                if not ka.get("ok") and ka.get("rescan_required"):
                    # 后台已标记「需要重新扫码」的账号不会出现在 renew_need 里，此时 ids 为空；
                    # 后台会按 QQ 反查已标记的启用 qqmini 账号补齐。同一 QQ 送达成功后不再每轮重复通知，
                    # 直到掉线守护重新看到该 QQ 在线（重新扫码恢复）或进程重启。
                    uin = sorted(RENEW_UINS)[0] if RENEW_UINS else ""
                    if uin and uin in _rescan_notified:
                        log("renew_loop: 掉线守护仍判定快速登录凭证失效（QQ %s 已通知过，等待重新扫码）" % uin)
                    else:
                        log("renew_loop: 掉线守护判定快速登录凭证失效：%s" % _safe_err(ka.get("detail"), 200))
                        ids = []
                        try:
                            due = renew_needed(True)
                            ids = [a["id"] for a in ((due[0] if isinstance(due, tuple) else due) or [])
                                   if a.get("qq_uin") == uin]
                        except Exception as e:
                            log("renew_loop: 查询待续账号失败（%s）" % type(e).__name__)
                        if _send_alert(uin, ids, ka.get("detail") or "", 1, rescan_required=True) and uin:
                            _rescan_notified.add(uin)
                elif not ka.get("ok"):
                    log("renew_loop: 掉线守护未恢复在线：%s" % _safe_err(ka.get("detail"), 200))
            res = renew_cycle(False)
            log("renew_loop: ok=%s detail=%s" % (res.get("ok"), _safe_err(res.get("detail"), 240)))
        except Exception as e:
            _set_last("", False, "续期线程异常（%s）" % type(e).__name__)
            log("renew_loop error %s" % type(e).__name__)
        time.sleep(RENEW_INTERVAL)


def wait_webui_ready(timeout=120):
    """容器重启后等 WebUI 可用。"""
    end = time.time() + timeout
    last = ""
    _save_cred("")
    while time.time() < end:
        try:
            webui("/QQLogin/CheckLoginStatus")
            return True
        except Exception as e:
            last = repr(e)[:120]
            time.sleep(3)
    log("webui not ready: %s" % last)
    return False


def restart_qq(reason):
    log("restart %s: %s" % (QQ_CONTAINER, reason))
    if QQ_RESTART_CMD:
        # 原生进程部署：执行配置的本机重启脚本（内部负责停旧 QQ、必要时拉起 Xvfb、重启 QQ/NapCat）。
        try:
            rc = subprocess.call(QQ_RESTART_CMD, shell=True, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            if rc != 0:
                log("restart cmd rc=%s: %s" % (rc, QQ_RESTART_CMD))
        except Exception as e:
            log("restart cmd error %s" % type(e).__name__)
    else:
        subprocess.call(["docker", "restart", QQ_CONTAINER], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _save_cred("")
    return wait_webui_ready()


def qr_ready():
    """WebUI 能否签发新二维码。返回 (ok, message)。"""
    try:
        d = webui("/QQLogin/GetQQLoginQrcode")
        return True, ""
    except Exception as e:
        m = str(e)
        return False, m


def ensure_qr_ready():
    """登录服务仍在重启则等待；WebUI 仍认为「已登录」(注销后的残留状态) 则重启容器。"""
    for i in range(25):
        ok, m = qr_ready()
        if ok:
            return True
        low = m.lower()
        if "restarting" in low:
            time.sleep(3)
            continue
        if "logined" in low or "logged" in low:
            if not restart_qq("stale login state: " + m[:80]):
                return False
            continue
        time.sleep(2)
    return False


def qq_logout():
    """优先走插件原生注销；仍在线则重启容器。最后确认 WebUI 能签发新二维码。"""
    r = plugin("/logout")
    for _ in range(10):
        if not qq_logged_in()["online"]:
            break
        time.sleep(1)
    else:
        restart_qq("still online after plugin logout")
    ok, m = qr_ready()
    if not ok and "restarting" not in m.lower():
        # 插件 offLine 后 WebUI 的登录标记不清理，下一次取二维码会报 QQ Is Logined
        if not restart_qq("qr not ready after logout: " + m[:80]):
            return "fail:" + json.dumps(r, ensure_ascii=False)[:200]
    for _ in range(15):
        if qr_ready()[0]:
            break
        time.sleep(2)
    return "ok:" + json.dumps(r, ensure_ascii=False)[:200]


def rotate_logout(reason=""):
    """轮换池释放登录位：注销当前 QQ，保留本地快速登录凭证。调用方必须持有 _renew_lock。"""
    if not ROTATE_MODE:
        return "disabled"
    try:
        info = qq_logged_in()
    except Exception as e:
        log("rotate: 查询在线状态失败（%s）" % type(e).__name__)
        return "status_error"
    if not info.get("online"):
        return "already_idle"
    uin = info.get("uin") or "?"
    try:
        qq_logout()
    except Exception as e:
        log("rotate: 注销 QQ %s 失败（%s）" % (uin, type(e).__name__))
        return "logout_error"
    try:
        still_online = bool(qq_logged_in().get("online"))
    except Exception:
        still_online = False
    if still_online:
        log("rotate: 注销后 QQ %s 仍在线，稍后重试" % uin)
        return "still_online"
    log("rotate: QQ %s 已注销，登录位已释放（%s）" % (uin, reason or "idle"))
    return "ok"


def get_qrcode():
    """返回 data:image/png;base64,..."""
    ensure_qr_ready()
    d = None
    for _ in range(20):
        try:
            d = webui("/QQLogin/RefreshQRcode")
            d = webui("/QQLogin/GetQQLoginQrcode") or d
            break
        except Exception as e:
            if "restarting" not in str(e).lower():
                raise
            time.sleep(3)
    q = ""
    if isinstance(d, dict):
        q = d.get("qrcode") or d.get("qrcodeurl") or d.get("qrCode") or ""
    elif isinstance(d, str):
        q = d
    if q.startswith("data:image"):
        return q
    if q.startswith("base64://"):
        q = q[9:]
    if len(q) > 128:
        return "data:image/png;base64," + q
    # NapCat 只给二维码链接时，读它落盘的二维码图片（挂载在宿主机）
    p = os.path.join(QQ_HOME, "napcat", "cache", "qrcode.png")
    if os.path.isfile(p) and time.time() - os.path.getmtime(p) < 600:
        with open(p, "rb") as f:
            return "data:image/png;base64," + base64.b64encode(f.read()).decode("ascii")
    raise RuntimeError("未取得二维码图片: %s" % q[:80])


# ---------------- 会话 ----------------
class Session(object):
    def __init__(self, sid):
        self.sid = sid
        self.state = "starting"      # starting/waiting/scanned/logging_in/loading_roles/choosing/ingesting/done/failed/expired
        self.qr = ""
        self.qrurl = ""
        self.uin = ""
        self.nick = ""
        self.msg = ""
        self.created = time.time()
        self.updated = time.time()
        self.result = {}
        self.roles = []              # 扫码后查到的区服角色，等用户在页面上选一个
        self.cred = None             # 该次扫码换到的登录态（仅内存，选完角色才入库）
        self.chosen = ""             # 用户选中的 roleId
        self.link = ""               # 该会话绑定的一次性链接 token
        self.card = ""               # 该会话绑定的卡密凭证（ticket）
        self.lock_held = False       # 轮换池模式下是否持有 _renew_lock


SESSIONS = {}
SESS_LOCK = threading.Lock()

# ---------------- 一次性链接 ----------------
LINKS = {}          # token -> {token, created, expires, state, sid, used_at, account}
LINK_TTL = 600      # 链接有效期 10 分钟
LINK_KEEP = 7200    # 内存里保留 2 小时便于查状态


def mint_link(platform="qq"):
    """生成一条全新的一次性链接 token（32 位十六进制，不可猜）。"""
    tok = secrets.token_hex(16)
    now = time.time()
    with SESS_LOCK:
        for k in list(LINKS):
            if now - LINKS[k]["created"] > LINK_KEEP:
                del LINKS[k]
        LINKS[tok] = {"token": tok, "created": now, "expires": now + LINK_TTL,
                      "state": "unused", "sid": "", "used_at": 0, "account": None,
                      "platform": (platform or "qq")}
    log("link minted %s… ttl=%ds" % (tok[:8], LINK_TTL))
    return LINKS[tok]


def link_get(tok):
    with SESS_LOCK:
        v = LINKS.get(tok)
    if not v:
        return None
    if v["state"] in ("unused", "in_use") and time.time() > v["expires"]:
        with SESS_LOCK:
            v["state"] = "expired"
    return v


def link_set(tok, **kw):
    with SESS_LOCK:
        v = LINKS.get(tok)
        if v:
            v.update(kw)
    return v


def link_url(tok, with_key=True):
    base = (CFG.get("PAGE_BASE") or "").strip().rstrip("/")
    if not base:
        raise RuntimeError("缺少 qqlogin.env 配置项 PAGE_BASE")
    base += "/"
    u = base + "?t=" + tok
    if with_key:
        u += "&k=" + urllib.parse.quote(CFG.get("PAGE_KEY", ""))
    return u


def run_session(sess):
    def pick(d, *keys):
        for k in keys:
            if isinstance(d, dict) and d.get(k) not in (None, ""):
                return d[k]
        return None

    try:
        if ROTATE_MODE:
            sess.msg = "轮换池正忙，等待当前任务完成…"
            _renew_lock.acquire()
            sess.lock_held = True
            try:
                cur = qq_logged_in()
                if cur.get("online"):
                    rotate_logout("before qr session")
            except Exception as e:
                log("session %s pre-logout error %s" % (sess.sid, type(e).__name__))
        sess.qr = get_qrcode()
        sess.state = "waiting"
        sess.msg = "请用手机 QQ 扫码"
        deadline = time.time() + 150
        last = ""
        while time.time() < deadline:
            time.sleep(2)
            d = webui("/QQLogin/CheckLoginStatus")
            s = json.dumps(d, ensure_ascii=False).lower()
            state = str(pick(d, "loginPhase", "state", "status") or "").lower()
            online = isinstance(d, dict) and d.get("isLogin") is True
            if state != last:
                log("session %s phase=%s isLogin=%s" % (sess.sid, state, online))
            if isinstance(d, dict) and isinstance(d.get("qrcodeurl"), str) and d["qrcodeurl"].startswith("http"):
                sess.qrurl = d["qrcodeurl"]
            if online or "logged_in" in state or "success" in state or "confirmed" in state:
                sess.state = "logging_in"
                sess.msg = "已确认，正在登录"
                break
            if "expired" in state or "timeout" in state or "过期" in s:
                sess.state = "expired"
                sess.msg = "二维码已过期，请刷新页面重新打开"
                return
            if "cancel" in s and "cancel" not in last:
                sess.state = "failed"
                sess.msg = "已在手机上取消登录"
                return
            if ("scan" in state and "wait" not in state) or "scanned" in s or "已扫码" in s or "待确认" in s:
                if sess.state != "scanned":
                    sess.state = "scanned"
                    sess.msg = "已扫码，请在手机上点击「登录」确认"
            last = state
        else:
            sess.state = "expired"
            sess.msg = "二维码已过期，请刷新页面重新打开"
            return

        info = qq_logged_in()
        if not info["online"]:
            sess.state = "failed"
            sess.msg = "QQ 登录未完成：" + info["raw"][:200]
            return
        sess.uin, sess.nick = info["uin"], info["nick"]
        sess.msg = "QQ %s 已登录，正在获取小程序授权码" % (sess.nick or sess.uin)
        sess.updated = time.time()

        creds, errors = [], []
        # interactive=False 先试（静默授权，不打扰手机）；失败再试交互式
        for appid in (APPID_QQ,):
            code = ""
            for interactive in (False, True):
                r = plugin("/miniapp", {"appId": appid, "operation": "loginWithAppId", "interactive": interactive})
                if r.get("ok") and r.get("code"):
                    code = r["code"]
                    break
                errors.append("%s/%s:%s" % (appid, interactive, (r.get("error") or json.dumps(r.get("attempts"), ensure_ascii=False))[:160]))
                log("miniapp %s interactive=%s -> %s" % (appid, interactive, json.dumps(r, ensure_ascii=False)[:700]))
            log("got code for %s (len=%d) openId=%s" % (appid, len(code), ""))
            if not code:
                continue
            q = urllib.parse.urlencode({"a": "qqCodeToSession", "appid": appid, "js_code": code})
            try:
                j = http_json(AMS_LOGIN + "?" + q)
            except Exception as e:
                errors.append("%s ams err %r" % (appid, e))
                log("ams exchange error appid=%s %r" % (appid, e))
                continue
            c, perr = parse_ams_login(j, appid)
            if perr:
                errors.append("%s ams %s" % (appid, perr))
                log("ams exchange reject appid=%s %s" % (appid, perr))
                continue
            creds.append(c)
            _save_debug_cred(c)
            log("ams exchange ok appid=%s acctype=%s openid=%s" % (appid, c["acctype"], c["openid"][:6] + "***"))
            continue
            raw = j.get("rawData") if isinstance(j, dict) else None
            raw = raw if isinstance(raw, dict) else {}
            openid = raw.get("openid") or ""
            token = raw.get("accessToken") or raw.get("access_token") or raw.get("ieg_ams_session_token") or ""
            if openid and token:
                # QQ 小程序登录态：AMS 下发 ieg_ams_* 令牌（无 access_token），acctype 记为 qqmini
                if appid == APPID_QQ:
                    c = {"openid": openid, "access_token": token, "acctype": "qqmini", "appid": appid}
                    for k in ("ieg_ams_token", "ieg_ams_token_time", "ieg_ams_token_v2", "unionid"):
                        if raw.get(k) not in (None, ""):
                            c[k] = str(raw[k])
                else:
                    c = {"openid": openid, "access_token": token, "acctype": "qc", "appid": appid}
                creds.append(c)
                _save_debug_cred(c)
                log("ams exchange ok appid=%s acctype=%s openid=%s" % (appid, c["acctype"], openid[:6] + "***"))
            else:
                errors.append("%s ams %s" % (appid, json.dumps(j, ensure_ascii=False)[:200]))
        sess.result["errors"] = errors
        if not creds:
            sess.state = "failed"
            sess.msg = "授权码换取登录态失败：" + " | ".join(errors)[:400]
            return

        cred = creds[0]
        sess.cred = cred
        sess.state = "loading_roles"
        sess.msg = "已拿到登录态，正在查询区服角色…"
        sess.updated = time.time()
        roles, rraw = fetch_roles(cred)
        if not roles:
            if isinstance(rraw, dict) and rraw.get("_err"):
                sess.state = "failed"
                sess.msg = "查询区服角色失败：%s" % str(rraw)[:200]
            else:
                sess.result["roles_raw"] = rraw
                sess.state = "failed"
                sess.msg = "该 QQ 在「火影情报社」没有绑定角色，请先在游戏内绑定后再扫码"
            return

        # 登录态已拿到：默认保持 QQ 在线（续期线程靠它静默取码）；轮换池/用完即注销模式先释放登录位
        if not SESSION_KEEP_ONLINE:
            try:
                if ROTATE_MODE:
                    log("session %s logout before choosing -> %s" %
                        (sess.sid, rotate_logout("before role choice")))
                else:
                    log("session %s logout before choosing -> %s" % (sess.sid, qq_logout()))
            except Exception as e:
                log("logout error %r" % e)
            if sess.lock_held:
                sess.lock_held = False
                _renew_lock.release()

        sess.roles = roles
        sess.state = "choosing"
        sess.msg = "请选择要加入自动签到的角色"
        sess.updated = time.time()
        log("session %s roles=%s" % (sess.sid, json.dumps(roles, ensure_ascii=False)[:600]))

        deadline = time.time() + 900
        while time.time() < deadline and not sess.chosen:
            time.sleep(1)
        if not sess.chosen:
            sess.state = "expired"
            sess.msg = "超时未选择角色，登录态已丢弃，请重新扫码"
            return
        pick = [r for r in roles if r["roleId"] == sess.chosen][0]
        sess.state = "ingesting"
        sess.msg = "正在把「%s」加入签到后台…" % pick["roleName"]
        sess.updated = time.time()
        payload = dict(cred)
        payload.update({"link_token": sess.link or "",
                        "card_ticket": sess.card or "",
                        "remark": ("QQ" + sess.nick) if sess.nick else ("QQ" + sess.uin),
                        "roleId": pick["roleId"], "roleName": pick["roleName"],
                        "area": pick["area"], "platId": pick["platId"], "partition": pick["partition"]})
        try:
            r = http_json(CFG["BACKEND_URL"].rstrip("/") + "/api/accounts/ingest", payload,
                          headers={"X-Ingest-Key": CFG["INGEST_KEY"]}, timeout=60)
        except urllib.error.HTTPError as e:
            try:
                r = json.loads(e.read().decode("utf-8", "replace"))
            except Exception:
                r = {"error": "HTTP %s" % e.code}
        except Exception as e:
            r = {"error": repr(e)[:200]}
        sess.result["ingest"] = r
        log("ingest -> %s" % json.dumps(r, ensure_ascii=False)[:900])
        if isinstance(r, dict) and r.get("ok"):
            sess.state = "done"
            sess.msg = "成功：已加入「%s」（%s 区 Lv%s）" % (pick["roleName"], pick["partition"], pick["level"])
            _rescan_notified.discard(_norm_uin(sess.uin))
        else:
            sess.state = "failed"
            sess.msg = "入库失败：" + json.dumps(r, ensure_ascii=False)[:400]
    except Exception as e:
        sess.state = "failed"
        sess.msg = "异常：%r" % e
    finally:
        sess.updated = time.time()
        log("session %s end state=%s uin=%s msg=%s result=%s"
            % (sess.sid, sess.state, sess.uin, sess.msg, json.dumps(sess.result, ensure_ascii=False)[:1500]))
        if sess.lock_held:
            # 轮换池：会话异常结束也要释放登录位，再让续期/下一个扫码任务拿锁。
            try:
                if not SESSION_KEEP_ONLINE:
                    lr = rotate_logout("session cleanup") if ROTATE_MODE else qq_logout()
                    log("session %s logout -> %s" % (sess.sid, lr))
                    sess.result["logout"] = True
            except Exception as e:
                log("logout error %r" % e)
            finally:
                sess.lock_held = False
                try:
                    _renew_lock.release()
                except RuntimeError:
                    pass
        elif not SESSION_KEEP_ONLINE and not ROTATE_MODE:
            try:
                lr = qq_logout()
                log("session %s logout -> %s" % (sess.sid, lr))
            except Exception as e:
                log("logout error %r" % e)
            sess.result["logout"] = True
        if sess.link:
            st = {"done": "used", "failed": "failed", "expired": "expired"}.get(sess.state, "used")
            link_set(sess.link, state=st, used_at=time.time(),
                     account=(sess.result.get("ingest") or {}).get("account_id"))
            log("link %s… -> %s" % (sess.link[:8], st))


# ---------------- HTTP ----------------
CSS = """body{margin:0;background:#0f1320;color:#e8eaf0;font-family:-apple-system,system-ui,"PingFang SC","Microsoft YaHei",sans-serif}
.box{max-width:420px;margin:0 auto;padding:28px 22px 40px;text-align:center}
h1{font-size:20px;margin:0 0 6px}.sub{color:#8b93a7;font-size:13px;margin-bottom:22px}
.card{background:#181e30;border:1px solid #2a3350;border-radius:16px;padding:22px 18px}
#qr{width:240px;height:240px;margin:0 auto;background:#fff;padding:10px;border-radius:12px;display:none}
#ph{width:240px;height:240px;margin:0 auto;display:flex;align-items:center;justify-content:center;color:#5b6480;font-size:14px}
.st{margin-top:16px;font-size:16px;font-weight:600}.msg{margin-top:6px;font-size:13px;color:#9aa3ba;word-break:break-all;white-space:pre-wrap}
.ok{color:#3ddc84}.bad{color:#ff6b6b}.warn{color:#ffc857}
button{margin-top:22px;background:#3d7bff;color:#fff;border:0;border-radius:10px;padding:12px 26px;font-size:15px}
.small{margin-top:14px;font-size:12px;color:#5b6480;line-height:1.7}
#roles{display:none;margin-top:18px;text-align:left}
#roles .tip{font-size:13px;color:#8b93a7;margin-bottom:10px}
#roles .role{display:flex;justify-content:space-between;align-items:center;gap:10px;background:#20283d;border:1px solid #2f3a5c;border-radius:12px;padding:14px 16px;margin-bottom:10px;cursor:pointer}
#roles .role:active{background:#26314a}
#roles .rn{font-size:15px;font-weight:600;color:#e8eaf0}
#roles .rm{font-size:12px;color:#8b93a7}
#roles .role .go{font-size:12px;color:#3d7bff;white-space:nowrap}
.badge{display:inline-block;margin-bottom:14px;padding:4px 10px;border-radius:999px;background:#20283d;color:#8b93a7;font-size:12px}"""

PAGE = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>火影情报社 · QQ 扫码登录</title><style>%s</style></head><body><div class="box">
<h1>火影情报社 · QQ 扫码登录</h1><div class="sub">这条链接只能用一次，扫码后选择要自动签到的角色</div>
<div class="card"><div id="ph">正在获取二维码…</div><img id="qr" alt="QQ 登录二维码">
<div class="st" id="st"></div><div class="msg" id="msg"></div>
<div id="roles"></div>
<a id="alt" href="#" style="display:none;margin-top:12px;font-size:13px;color:#3d7bff">在手机上打开本页？点此直接唤起 QQ 授权</a></div>
<button id="btn" onclick="regen()" style="display:none">重新生成链接</button>
<div class="small">1. 打开手机 QQ → 扫一扫<br>2. 扫描上方二维码 → 在手机上点「登录」确认<br>
3. 页面会列出这个 QQ 下的区服角色，点选要自动签到的那个<br>4. 只入库选中的角色；服务器会自动静默续期登录态（无需每天扫码）。轮换模式下取码后 QQ 会退出登录位，不会常驻在线<br>
本链接 10 分钟内有效，用一次即作废</div></div>
<script>
var sid="",timer=null;
function qs(n){var m=new RegExp('[?&]'+n+'=([^&]*)').exec(location.search);return m?decodeURIComponent(m[1]):''}
function show(s){var q=document.getElementById('qr'),p=document.getElementById('ph'),st=document.getElementById('st'),m=document.getElementById('msg');
 p.style.display=s.qr?'none':'flex';q.style.display=s.qr?'block':'none';if(s.qr)q.src=s.qr;
 st.textContent=s.state_text||'';st.className='st '+(s.state=='done'?'ok':(s.state=='failed'||s.state=='expired'||s.state=='used')?'bad':'warn');
 var a=document.getElementById('alt');a.style.display=(s.state=='waiting'&&s.qrurl)?'block':'none';if(s.qrurl)a.href=s.qrurl;
 m.textContent=s.msg||'';document.getElementById('btn').style.display=(s.state=='done'||s.state=='failed'||s.state=='expired'||s.state=='used')?'inline-block':'none';
 renderRoles(s.roles||[]);}
function renderRoles(rs){var box=document.getElementById('roles');
 if(!rs.length){box.style.display='none';box.innerHTML='';return}
 if(box.getAttribute('data-n')==String(rs.length)&&box.style.display=='block')return;
 box.innerHTML='<div class="tip">这个 QQ 下查到 '+rs.length+' 个角色，选择要自动签到的那个：</div>';
 for(var i=0;i<rs.length;i++){(function(r){
   var d=document.createElement('div');d.className='role';
   d.innerHTML='<span><span class="rn">'+esc(r.roleName)+'</span><br><span class="rm">'+esc(r.partition)+' 区 · Lv'+esc(r.level)+'</span></span><span class="go">选这个 ›</span>';
   d.onclick=function(){choose(r.roleId)};
   box.appendChild(d);})(rs[i]);}
 box.setAttribute('data-n',String(rs.length));box.style.display='block';}
function esc(v){return String(v==null?'':v).replace(/[<>&"]/g,function(c){return {'<':'&lt;','>':'&gt;','&':'&amp;','"':'&quot;'}[c]})}
function choose(rid){var box=document.getElementById('roles');box.style.display='none';
 document.getElementById('msg').textContent='正在加入签到后台…';
 fetch('api/choose'+location.search,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({sid:sid,roleId:rid})})
  .then(function(r){return r.json()}).then(function(j){if(!j.ok){document.getElementById('msg').textContent='选择失败：'+(j.error||'');box.style.display='block'}else{poll()}})
  .catch(function(){document.getElementById('msg').textContent='网络错误，请刷新重试'});}
function regen(){var k=qs('k');if(!k){document.getElementById('msg').textContent='请回到面板点「扫码登录」重新生成';return}
 document.getElementById('msg').textContent='正在生成新链接…';
 fetch('api/mint?k='+encodeURIComponent(k),{method:'POST'}).then(function(r){return r.json()}).then(function(j){
  if(j.token){location.href='?t='+j.token+'&k='+encodeURIComponent(k)}else{document.getElementById('msg').textContent='生成失败，请回面板重试'}})
  .catch(function(){document.getElementById('msg').textContent='网络错误'});}
function openSess(){fetch('api/open'+location.search,{method:'POST'}).then(function(r){return r.json()}).then(function(j){
  if(j.error){document.getElementById('ph').style.display='none';show({state:j.state||'failed',state_text:j.state_text||'链接不可用',msg:j.error});return}
  sid=j.sid;show(j);clearInterval(timer);timer=setInterval(poll,1500);})
  .catch(function(){document.getElementById('msg').textContent='网络错误，请刷新';});}
function poll(){fetch('api/status'+location.search+'&sid='+sid).then(function(r){return r.json()}).then(function(j){show(j);
  if(j.state=='done'||j.state=='failed'||j.state=='expired'||j.state=='used')clearInterval(timer);}).catch(function(){});}
openSess();
</script></body></html>"""

INFO = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>火影情报社 · 扫码登录</title><style>%s</style></head><body><div class="box">
<h1>火影情报社 · QQ 扫码登录</h1><div class="sub">一次性链接</div>
<div class="card"><div class="badge">%s</div>
<div class="st bad" id="st">%s</div><div class="msg" id="msg">%s</div></div>
<button id="btn" onclick="regen()"%s>重新生成链接</button>
<div class="small">每条链接只能用一次，用过的链接再打开会提示已使用；过期后同样需要重新生成。</div></div>
<script>
function qs(n){var m=new RegExp('[?&]'+n+'=([^&]*)').exec(location.search);return m?decodeURIComponent(m[1]):''}
function regen(){var k=qs('k');if(!k){document.getElementById('msg').textContent='请回到面板点「扫码登录」重新生成';return}
 fetch('api/mint?k='+encodeURIComponent(k),{method:'POST'}).then(function(r){return r.json()}).then(function(j){
  if(j.token){location.href='?t='+j.token+'&k='+encodeURIComponent(k)}else{document.getElementById('msg').textContent='生成失败'}})
  .catch(function(){document.getElementById('msg').textContent='网络错误'});}
</script></body></html>"""


def page_html():
    return PAGE % CSS


def info_html(badge, title, msg, key=""):
    btn = "" if key else ' style="display:none"'
    return INFO % (CSS, badge, title, msg, btn)


class Handler(BaseHTTPRequestHandler):
    server_version = "nginx"

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        b = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, fmt, *args):
        pass

    @staticmethod
    def _strip(path):
        return path[len("/qqlogin"):] if path.startswith("/qqlogin/") else path

    def _authed(self, path):
        key = CFG.get("PAGE_KEY", "")
        m = re.search(r"[?&]k=([^&]+)", path)
        return bool(key) and m is not None and urllib.parse.unquote(m.group(1)) == key

    @staticmethod
    def _q(path, name, default=""):
        u = urllib.parse.urlparse(path)
        return urllib.parse.parse_qs(u.query).get(name, [default])[0]

    def _snapshot(self, s, link=None):
        d = {"sid": s.sid, "state": s.state,
             "state_text": {"starting": "正在获取二维码", "waiting": "等待扫码", "scanned": "已扫码，待确认",
                            "logging_in": "正在登录", "loading_roles": "正在查询区服角色", "choosing": "请选择角色",
                            "ingesting": "正在入库", "done": "登录成功", "failed": "失败", "expired": "已过期",
                            "used": "链接已使用"}.get(s.state, ""),
             "msg": s.msg, "qr": s.qr if s.state == "waiting" else "",
             "qrurl": s.qrurl if s.state == "waiting" else "",
             "uin": s.uin, "nick": s.nick,
             "roles": s.roles if s.state == "choosing" else []}
        if link:
            d["link_state"] = link["state"]
            d["expires_at"] = int(link["expires"])
            d["ttl_left"] = max(0, int(link["expires"] - time.time()))
        return d

    def do_OPTIONS(self):
        return self._send(204, "")

    def do_GET(self):
        path = self._strip(self.path)
        u = urllib.parse.urlparse(path)
        if u.path == "/healthz":
            return self._send(200, '{"ok": true}')
        if u.path in ("/", "/index.html"):
            tok = self._q(path, "t")
            key = self._q(path, "k")
            if not tok:
                # 只带页面密钥（?k=）时自动签发一条一次性链接，再 302 到 ?t= 页面。
                # 这样面板可以直接 iframe 这个地址出码，手机上也能直接打开。
                if key and self._authed(path):
                    link = mint_link(self._q(path, "platform") or "qq")
                    self.send_response(302)
                    self.send_header("Location", "?t=%s&k=%s"
                                     % (link["token"], urllib.parse.quote(key)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                return self._send(200, info_html("无链接参数", "请从面板点「扫码登录」获取链接",
                                                 "当前地址里没有一次性令牌，链接可能被截断。"), "text/html; charset=utf-8")
            link = link_get(tok)
            if not link:
                return self._send(200, info_html("链接无效", "链接不存在或已失效", "请回到面板重新生成一条新链接。"),
                                  "text/html; charset=utf-8")
            if link["state"] == "used":
                return self._send(200, info_html("已使用", "这条链接已经用过了",
                                                 "一次性链接成功登录后立即作废，不能重复使用。请重新生成。", key),
                                  "text/html; charset=utf-8")
            if link["state"] == "expired":
                return self._send(200, info_html("已过期", "这条链接已过期",
                                                 "链接有效期 10 分钟，请重新生成。", key),
                                  "text/html; charset=utf-8")
            if link["state"] == "failed":
                return self._send(200, info_html("已作废", "这条链接的扫码流程已结束（失败或取消）",
                                                 "为避免重复使用，链接已作废，请重新生成。", key),
                                  "text/html; charset=utf-8")
            return self._send(200, page_html(), "text/html; charset=utf-8")
        if u.path == "/api/renew":
            if not self._authed(path):
                return self._send(403, '{"error": "forbidden"}')
            return self._send(200, json.dumps(LAST_RENEW, ensure_ascii=False))
        if u.path == "/api/last":
            with SESS_LOCK:
                s = max(SESSIONS.values(), key=lambda x: x.created) if SESSIONS else None
                d = {"state": s.state, "msg": s.msg, "uin": s.uin, "nick": s.nick, "result": s.result} if s else {"state": "none"}
            return self._send(200, json.dumps(d, ensure_ascii=False))
        if u.path == "/api/status":
            tok = self._q(path, "t")
            sid = self._q(path, "sid")
            link = link_get(tok) if tok else None
            with SESS_LOCK:
                s = SESSIONS.get(sid) if sid else None
                if s is None and link and link.get("sid"):
                    s = SESSIONS.get(link["sid"])
            if s is None:
                if link:
                    st = {"used": "used", "expired": "expired", "failed": "failed"}.get(link["state"], link["state"])
                    txt = {"used": "链接已使用", "expired": "链接已过期", "failed": "链接已作废",
                           "unused": "等待扫码"}.get(st, st)
                    return self._send(200, json.dumps({"state": st, "state_text": txt,
                                                       "msg": "", "link_state": link["state"],
                                                       "expires_at": int(link.get("expires") or 0),
                                                       "ttl_left": max(0, int((link.get("expires") or 0) - time.time()))},
                                                      ensure_ascii=False))
                return self._send(404, '{"error": "session not found"}')
            return self._send(200, json.dumps(self._snapshot(s, link), ensure_ascii=False))
        return self._send(404, "Not Found", "text/plain")

    def do_POST(self):
        path = self._strip(self.path)
        u = urllib.parse.urlparse(path)
        if u.path == "/api/renew":
            if not self._authed(path):
                return self._send(403, '{"error": "forbidden"}')
            if not (KEEP_QQ_ONLINE or ROTATE_MODE):
                return self._send(409, '{"error": "keep-online disabled"}')
            # 手动续期也必须按账号归属 QQ 分组切换；不能拿当前在线 QQ 硬套全部账号。
            threading.Thread(target=lambda: renew_cycle(force=True), daemon=True).start()
            return self._send(202, '{"ok": true, "started": true}')
        if u.path == "/api/mint":
            if not self._authed(path):
                return self._send(403, '{"error": "forbidden"}')
            link = mint_link(self._q(path, "platform") or "qq")
            return self._send(200, json.dumps({"token": link["token"], "url": link_url(link["token"]),
                                               "expires_at": int(link["expires"]), "ttl": LINK_TTL,
                                               "ttl_left": max(0, int(link["expires"] - time.time()))},
                                              ensure_ascii=False))
        if u.path == "/api/open":
            tok = self._q(path, "t")
            link = link_get(tok)
            if not link:
                return self._send(410, json.dumps({"error": "链接无效", "state": "failed", "state_text": "链接无效"},
                                                  ensure_ascii=False))
            if link["state"] == "used":
                return self._send(410, json.dumps({"error": "这条链接已经用过了，请重新生成", "state": "used",
                                                   "state_text": "链接已使用"}, ensure_ascii=False))
            if link["state"] == "expired":
                return self._send(410, json.dumps({"error": "这条链接已过期，请重新生成", "state": "expired",
                                                   "state_text": "已过期"}, ensure_ascii=False))
            if link["state"] == "failed":
                return self._send(410, json.dumps({"error": "这条链接已作废，请重新生成", "state": "failed",
                                                   "state_text": "已作废"}, ensure_ascii=False))
            if link["state"] == "in_use" and link.get("sid"):
                with SESS_LOCK:
                    s = SESSIONS.get(link["sid"])
                if s is not None:
                    return self._send(200, json.dumps(self._snapshot(s, link), ensure_ascii=False))
            # 全新链接：占用并开跑
            try:
                info = qq_logged_in()
            except Exception as e:
                return self._send(502, json.dumps({"error": "NapCat 不可用：%r" % e}, ensure_ascii=False))
            # 轮换池模式下由 run_session 在持有 _renew_lock 时注销当前 QQ，
            # 避免续期线程正在使用在线 QQ 时被扫码请求挤下线。
            if info["online"] and not ROTATE_MODE:
                try:
                    qq_logout()
                except Exception:
                    pass
            sid = hashlib.sha1(os.urandom(16)).hexdigest()[:16]
            s = Session(sid)
            s.link = tok
            s.card = self._q(path, "card") or ""
            link_set(tok, state="in_use", sid=sid)
            with SESS_LOCK:
                for k in list(SESSIONS):
                    if time.time() - SESSIONS[k].created > 1800:
                        del SESSIONS[k]
                SESSIONS[sid] = s
            threading.Thread(target=run_session, args=(s,), daemon=True).start()
            for _ in range(40):
                time.sleep(0.25)
                if s.state != "starting":
                    break
            return self._send(200, json.dumps(self._snapshot(s, link_get(tok)), ensure_ascii=False))
        if u.path == "/api/choose":
            if not self._authed(path):
                return self._send(403, '{"error": "forbidden"}')
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8", "replace") or "{}")
            except Exception:
                return self._send(400, '{"error": "bad json"}')
            sid = str(body.get("sid") or "")
            rid = str(body.get("roleId") or "")
            with SESS_LOCK:
                s = SESSIONS.get(sid)
                if not s:
                    return self._send(404, '{"error": "session not found"}')
                if s.state != "choosing":
                    return self._send(409, json.dumps({"error": "当前状态不可选角色", "state": s.state}, ensure_ascii=False))
                if rid not in [r["roleId"] for r in s.roles]:
                    return self._send(400, '{"error": "roleId not in list"}')
                s.chosen = rid
            log("session %s chosen roleId=%s" % (sid, rid))
            return self._send(200, '{"ok": true}')
        return self._send(404, "Not Found", "text/plain")


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "probe":
        print("login status:", json.dumps(qq_logged_in(), ensure_ascii=False))
        print("plugin status:", json.dumps(plugin("/status", method="GET"), ensure_ascii=False)[:600])
        sys.exit(0)
    port = int(CFG.get("PORT", "8090"))
    srv = ThreadingHTTPServer((BIND_HOST, port), Handler)
    log("listening on %s:%d keep_online=%s rotate=%s" % (BIND_HOST, port, KEEP_QQ_ONLINE, ROTATE_MODE))
    if (KEEP_QQ_ONLINE or ROTATE_MODE) and CFG.get("RENEW_ENABLED", "1") != "0":
        threading.Thread(target=renew_loop, daemon=True).start()
    srv.serve_forever()
