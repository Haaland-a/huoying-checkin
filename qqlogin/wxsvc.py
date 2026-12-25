#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
火影情报社 · 微信扫码取登录态服务（acctype=wx）
与 qqlogin 服务并列运行。流程：
  打开链接 → 服务器用 hyrz 官网的微信网页登录生成二维码 → 手机微信扫码确认
  → 拿到 wx_code → codeToOpenId.php 换 openid/access_token/refresh_token
  → AMS 查该微信下的游戏角色 → 页面选角色 → 回调签到后台入库。
不需要微信客户端，不需要 AppSecret。仅用标准库（兼容 Python 3.6）。
"""
import base64
import json
import os
import re
import secrets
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
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip().strip('"').strip("'")
    except IOError:
        pass
    return conf


CFG = load_conf()
BACKEND = (CFG.get("BACKEND_URL") or "").rstrip("/")
INGEST_KEY = CFG.get("INGEST_KEY", "")
PAGE_KEY = CFG.get("PAGE_KEY", "")
PAGE_BASE = (CFG.get("WX_PAGE_BASE") or "").strip().rstrip("/") + "/"

APPID_WX = "wx82dd7436af5db835"       # hyCommon.js: wx_appid // 火影手游
WX_HOST = "hyrz.qq.com"
WX_REDIRECT = ("https://hyrz.qq.com/comm-htdocs/login/milosdk/wx_pc_redirect.html"
               "?appid=%s&sServiceType=hyrz&originalUrl=" % APPID_WX)
QRCONNECT = "https://open.weixin.qq.com/connect/qrconnect"
LP_URL = "https://lp.open.weixin.qq.com/connect/l/qrconnect"
QRCODE_URL = "https://open.weixin.qq.com/connect/qrcode/"
EXCHANGE_URL = "https://apps.game.qq.com/ams/ame/codeToOpenId.php"

AMS_BASE = "https://x8m8.ams.game.qq.com/ams/ame/amesvr"
AMS_ACTIVITY_ID = "576370"
AMS_EAS = ("eas_url=http%3A%2F%2Fwechatmini.qq.com%2F-%2F-%2F"
           "&eas_refer=http%3A%2F%2Fwechatmini.qq.com%2F-%2F-%2F&e_code=0")
AMS_UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/120.0.0.0 Mobile Safari/537.36")
G_TK = "1842395457"
I_FLOW_BIND = "1143990"
I_FLOW_RECENT = "1143943"


def log(msg):
    print(time.strftime("%m-%d %H:%M:%S"), "[wxlogin]", msg, flush=True)


def http_raw(url, data=None, headers=None, timeout=20):
    h = {"User-Agent": "Mozilla/5.0"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h,
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), dict(resp.headers)


def http_text(url, headers=None, timeout=20):
    raw, _ = http_raw(url, headers=headers, timeout=timeout)
    return raw.decode("utf-8", "replace")


def http_json(url, data=None, headers=None, timeout=20):
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
    body = None if data is None else json.dumps(data).encode("utf-8")
    txt = http_text(url, headers=h, timeout=timeout) if body is None else None
    if body is not None:
        raw, _ = http_raw(url, data=body, headers=h, timeout=timeout)
        txt = raw.decode("utf-8", "replace")
    try:
        return json.loads(txt)
    except Exception:
        return {"_raw": txt[:500]}


# ---------------- 微信二维码 ----------------
def wx_new_qr():
    """生成一张微信扫码二维码，返回 (uuid, png_bytes)。"""
    url = ("%s?appid=%s&redirect_uri=%s&response_type=code&scope=snsapi_login&state=1"
           % (QRCONNECT, APPID_WX, urllib.parse.quote(WX_REDIRECT, safe="")))
    html = http_text(url, timeout=25)
    m = re.search(r"connect/qrcode/([A-Za-z0-9_\-]{8,})", html)
    if not m:
        raise RuntimeError("未能从 qrconnect 页面解析出 uuid")
    uuid = m.group(1)
    raw, hdr = http_raw(QRCODE_URL + uuid, timeout=25,
                        headers={"Referer": "https://open.weixin.qq.com/"})
    if not raw or len(raw) < 200:
        raise RuntimeError("二维码下载失败 len=%d" % len(raw))
    return uuid, raw


def wx_poll(uuid):
    """轮询扫码状态，返回 (errcode, text)。408=等待 404=已扫 405=确认 403=过期"""
    url = "%s?uuid=%s&_=%d" % (LP_URL, uuid, int(time.time() * 1000))
    txt = http_text(url, timeout=25, headers={"Referer": "https://open.weixin.qq.com/"})
    m = re.search(r"wx_errcode=(\d+)", txt)
    return (m.group(1) if m else "?"), txt


def wx_code_from(text):
    m = (re.search(r"wx_code\s*=\s*'([^']+)'", text)
         or re.search(r'wx_code\s*=\s*"([^"]+)"', text))
    if m:
        return m.group(1)
    m = re.search(r"[?&]code=([A-Za-z0-9_\-]{8,})", text)
    return m.group(1) if m else ""


def wx_exchange(code):
    """code → openid/access_token/refresh_token。注意 sServiceType 必须是 hyrz。"""
    q = urllib.parse.urlencode({
        "appid": APPID_WX, "wxcode": code, "wxcodedomain": WX_HOST,
        "acctype": "wx", "sServiceType": "hyrz",
    })
    txt = http_text(EXCHANGE_URL + "?" + q, timeout=20,
                    headers={"Referer": "https://%s/" % WX_HOST})
    try:
        j = json.loads(txt)
    except Exception:
        return None, txt[:200]
    if str(j.get("iRet")) != "0":
        return None, txt[:200]
    inner = j.get("sMsg") or ""
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except Exception:
            return None, "sMsg 解析失败"
    return inner, ""


def wx_refresh(openid, refresh_token):
    """用 refresh_token 换新的 access_token（旧的会被微信作废）。"""
    q = urllib.parse.urlencode({"appid": APPID_WX, "grant_type": "refresh_token",
                                "refresh_token": refresh_token})
    txt = http_text("https://api.weixin.qq.com/sns/oauth2/refresh_token?" + q, timeout=20)
    try:
        j = json.loads(txt)
    except Exception:
        return None
    if j.get("errcode"):
        return None
    return j


# ---------------- AMS 查角色 ----------------
def ams_flow(cred, flow_id):
    cookie = ("openid=%s; acctype=wx; appid=%s; access_token=%s"
              % (cred["openid"], APPID_WX, cred["access_token"]))
    url = ("%s?ameVersion=0.3&sServiceType=hyrz&iActivityId=%s&game=hyrz&%s"
           % (AMS_BASE, AMS_ACTIVITY_ID, AMS_EAS))
    body = ("iActivityId=%s&iFlowId=%s&sOpenid=%s&openId=%s&g_tk=%s"
            % (AMS_ACTIVITY_ID, flow_id, cred["openid"], cred["openid"], G_TK)).encode("utf-8")
    req_headers = {"Cookie": cookie, "User-Agent": AMS_UA,
                   "Content-Type": "application/x-www-form-urlencoded",
                   "Referer": "https://servicewechat.com/%s/244/page-frame.html" % APPID_WX}
    raw, _ = http_raw(url, data=body, headers=req_headers, timeout=20)
    txt = raw.decode("utf-8", "replace")
    try:
        return json.loads(txt)
    except Exception:
        return {"_raw": txt[:300]}


def fetch_roles(cred):
    """先查已绑定角色（微信渠道走 getBind），再回退最近登录角色。"""
    roles = []
    j = ams_flow(cred, I_FLOW_BIND)
    mr = j.get("modRet") or {}
    d = (mr.get("jData") or {})
    if isinstance(d, dict) and isinstance(d.get("data"), dict):
        d = d["data"]
    if isinstance(d, dict) and str(d.get("FroleId") or "").strip():
        roles.append({
            "roleId": str(d.get("FroleId", "")),
            "roleName": urllib.parse.unquote(str(d.get("FroleName", ""))),
            "area": str(d.get("Farea", "")),
            "platId": str(d.get("FplatId", "")),
            "partition": str(d.get("FPartition", "")),
            "level": str(d.get("FroleLevel", "")),
        })
    if roles:
        return roles, j
    j2 = ams_flow(cred, I_FLOW_RECENT)
    mr2 = j2.get("modRet") or {}
    lst = ((mr2.get("jData") or {}).get("recentRoleList") or [])
    for r in lst:
        roles.append({
            "roleId": str(r.get("Gid", "")),
            "roleName": urllib.parse.unquote(str(r.get("CharacName", ""))),
            "area": str(r.get("AreaId", "")),
            "platId": str(r.get("PlatId", "")),
            "partition": str(r.get("Partition", "")),
            "level": str(r.get("Level", "")),
        })
    roles.sort(key=lambda x: x.get("roleId", ""), reverse=True)
    return roles, j2


# ---------------- 一次性链接 ----------------
class Session(object):
    def __init__(self, sid, token=""):
        self.sid = sid
        self.token = token
        self.state = "starting"
        self.qr = ""
        self.uuid = ""
        self.msg = ""
        self.created = time.time()
        self.updated = time.time()
        self.roles = []
        self.cred = None
        self.chosen = ""
        self.result = {}


SESSIONS = {}
LINKS = {}
LOCK = threading.Lock()
LINK_TTL = 900
LINK_KEEP = 7200


def mint_link(platform="wx"):
    tok = secrets.token_hex(16)
    now = time.time()
    with LOCK:
        for k in list(LINKS):
            if now - LINKS[k]["created"] > LINK_KEEP:
                del LINKS[k]
        LINKS[tok] = {"token": tok, "created": now, "expires": now + LINK_TTL,
                      "state": "unused", "sid": "", "platform": platform}
    log("link minted %s… ttl=%ds" % (tok[:8], LINK_TTL))
    return LINKS[tok]


def link_get(tok):
    with LOCK:
        v = LINKS.get(tok)
    if not v:
        return None
    if v["state"] in ("unused", "in_use") and time.time() > v["expires"]:
        with LOCK:
            v["state"] = "expired"
    return v


def link_set(tok, **kw):
    with LOCK:
        v = LINKS.get(tok)
        if v:
            v.update(kw)
    return v


def link_url(tok):
    return PAGE_BASE + "?t=" + tok + "&k=" + urllib.parse.quote(PAGE_KEY)


STATE_TEXT = {
    "starting": "正在生成二维码…",
    "waiting": "请用微信扫码（5 分钟内有效，过期会自动刷新）",
    "scanned": "已扫码，请在手机上点「确认登录」",
    "confirmed": "已确认，正在换取登录态…",
    "loading_roles": "正在查询该微信下的游戏角色…",
    "choosing": "请选择要自动签到的角色",
    "ingesting": "正在写入后台…",
    "done": "已入库",
    "failed": "失败",
    "expired": "已超时，请重新生成链接",
}


def run_session(sess):
    try:
        for _attempt in range(3):          # 二维码过期自动重生成，最多 3 张
            uuid, png = wx_new_qr()
            sess.uuid = uuid
            sess.qr = "data:image/jpeg;base64," + base64.b64encode(png).decode("ascii")
            sess.state = "waiting"
            sess.updated = time.time()
            log("qr ready uuid=%s sid=%s" % (uuid, sess.sid))
            code = ""
            deadline = time.time() + 290
            while time.time() < deadline:
                ec, txt = wx_poll(uuid)
                if ec == "404" and sess.state != "scanned":
                    sess.state = "scanned"
                    sess.updated = time.time()
                    log("scanned sid=%s" % sess.sid)
                elif ec == "405":
                    code = wx_code_from(txt)
                    log("confirmed sid=%s code=%s" % (sess.sid, (code or "NONE")[:12]))
                    break
                elif ec == "403":
                    log("qr expired, regenerate sid=%s" % sess.sid)
                    break
                time.sleep(1.5)
            if code:
                break
        if not code:
            sess.state = "failed"
            sess.msg = "二维码已过期，请重新生成链接"
            return

        sess.state = "confirmed"
        sess.updated = time.time()
        inner, err = wx_exchange(code)
        if not inner:
            sess.state = "failed"
            sess.msg = "换取登录态失败：%s" % (err or "未知错误")
            log("exchange failed %s" % (err or "")[:200])
            return
        cred = {
            "openid": inner.get("openid", ""),
            "access_token": inner.get("access_token", ""),
            "refresh_token": inner.get("refresh_token", ""),
            "expires_in": inner.get("expires_in", 0),
            "acctype": "wx",
            "appid": APPID_WX,
        }
        sess.cred = cred
        log("cred ok openid=%s…%s" % (cred["openid"][:6], cred["openid"][-4:]))

        sess.state = "loading_roles"
        sess.updated = time.time()
        roles, raw = fetch_roles(cred)
        sess.roles = roles
        log("roles=%d sid=%s" % (len(roles), sess.sid))
        if not roles:
            sess.state = "failed"
            sess.msg = "这个微信下没有查到火影角色（未绑定/未登录过该游戏）"
            return

        sess.state = "choosing"
        sess.updated = time.time()
        t0 = time.time()
        while time.time() - t0 < 900:
            if sess.chosen:
                break
            time.sleep(0.5)
        if not sess.chosen:
            sess.state = "expired"
            sess.msg = "长时间未选择角色，已超时"
            return

        sess.state = "ingesting"
        sess.updated = time.time()
        role = None
        for r in sess.roles:
            if r["roleId"] == sess.chosen:
                role = r
                break
        if not role:
            sess.state = "failed"
            sess.msg = "所选角色不在列表中"
            return
        payload = {
            "openid": cred["openid"],
            "access_token": cred["access_token"],
            "refresh_token": cred.get("refresh_token", ""),
            "acctype": "wx",
            "appid": APPID_WX,
            "remark": "%s·微信" % role.get("roleName", ""),
            "roleId": role["roleId"],
            "roleName": role.get("roleName", ""),
            "area": role.get("area", ""),
            "platId": role.get("platId", ""),
            "partition": role.get("partition", ""),
            "link_token": sess.token,
        }
        j = http_json(BACKEND + "/api/accounts/ingest", payload,
                      headers={"X-Ingest-Key": INGEST_KEY}, timeout=40)
        log("ingest -> %s" % json.dumps(j, ensure_ascii=False)[:300])
        if isinstance(j, dict) and j.get("ok"):
            sess.state = "done"
            sess.result = j
            sess.msg = "已入库：%s" % role.get("roleName", "")
            link_set(sess.token, state="used", sid=sess.sid)
        else:
            sess.state = "failed"
            sess.msg = "后台入库失败：%s" % json.dumps(j, ensure_ascii=False)[:200]
    except Exception as e:
        sess.state = "failed"
        sess.msg = "%s: %s" % (type(e).__name__, e)
        log("session error sid=%s %s" % (sess.sid, e))
    finally:
        sess.updated = time.time()


def start_session(token):
    sid = secrets.token_hex(6)
    sess = Session(sid, token)
    with LOCK:
        SESSIONS[sid] = sess
        for k in list(SESSIONS):
            if time.time() - SESSIONS[k].created > 3600:
                SESSIONS.pop(k, None)
    t = threading.Thread(target=run_session, args=(sess,))
    t.daemon = True
    t.start()
    return sess


# ---------------- 页面 ----------------
PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>微信扫码登录 · 火影情报社签到</title>
<style>
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;
background:#f5f6f8;color:#1f2328;display:flex;justify-content:center;padding:24px 16px}
.wrap{width:100%;max-width:420px;background:#fff;border-radius:16px;padding:22px 20px 26px;
box-shadow:0 6px 28px rgba(15,23,42,.08)}
h1{font-size:17px;margin:0 0 4px}
.sub{font-size:12px;color:#6b7280;margin-bottom:16px}
.qrbox{width:100%;aspect-ratio:1/1;background:#f8fafc;border:1px solid #e5e7eb;border-radius:12px;
display:flex;align-items:center;justify-content:center;overflow:hidden}
.qrbox img{width:100%;height:100%;object-fit:contain}
.state{text-align:center;font-size:13px;margin-top:12px;color:#374151;min-height:20px}
.state.err{color:#d9463f}
.roles{margin-top:16px;display:none}
.roles.show{display:block}
.role{border:1px solid #e5e7eb;border-radius:10px;padding:11px 12px;margin-bottom:8px;cursor:pointer;
display:flex;justify-content:space-between;align-items:center;font-size:13px}
.role:active{background:#f3f4f6}
.role b{font-weight:600}
.role span{color:#6b7280;font-size:12px}
.tip{font-size:12px;color:#6b7280;line-height:1.7;margin-top:14px;border-top:1px solid #f0f1f3;padding-top:12px}
.spin{display:inline-block;width:14px;height:14px;border:2px solid #d1d5db;border-top-color:#f26b1d;
border-radius:50%;animation:s .8s linear infinite;vertical-align:-2px;margin-right:6px}
@keyframes s{to{transform:rotate(360deg)}}
</style></head>
<body><div class="wrap">
<h1>微信扫码登录</h1>
<div class="sub">用微信扫描下方二维码，确认后选择要自动签到的角色</div>
<div class="qrbox"><img id="qr" alt="二维码加载中"></div>
<div class="state" id="st"><span class="spin"></span>正在生成二维码…</div>
<div class="roles" id="roles"></div>
<div class="tip">1. 微信扫一扫，点「确认登录」<br>2. 页面会列出该微信下的火影角色<br>
3. 选一个角色，自动写入签到后台<br>4. 链接一次性使用，二维码 5 分钟有效</div>
</div>
<script>
var qs = location.search.replace(/^\\?/,'').split('&'), P = {};
qs.forEach(function(kv){ if(!kv) return; var i = kv.indexOf('=');
  P[kv.slice(0,i)] = decodeURIComponent(kv.slice(i+1)); });
var TOKEN = P.t || '', KEY = P.k || '', SID = '', timer = null;
function el(id){ return document.getElementById(id); }
function setState(t, err){ var e = el('st'); e.className = 'state' + (err ? ' err' : '');
  e.innerHTML = t; }
function esc(s){ return String(s == null ? '' : s).replace(/[&<>"']/g, function(c){
  return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]; }); }
function open_(){
  var x = new XMLHttpRequest();
  x.open('POST', 'api/open?t=' + encodeURIComponent(TOKEN), true);
  x.setRequestHeader('Content-Type','application/json');
  x.onload = function(){
    var d = {}; try { d = JSON.parse(x.responseText); } catch(e){}
    if (d.sid) { SID = d.sid; if (d.qr) el('qr').src = d.qr; poll(); }
    else setState('打开失败：' + (d.detail || x.status), true);
  };
  x.onerror = function(){ setState('网络错误，请刷新页面', true); };
  x.send('{}');
}
function poll(){
  if (timer) clearInterval(timer);
  timer = setInterval(tick, 1500); tick();
}
function tick(){
  var x = new XMLHttpRequest();
  x.open('GET', 'api/status?t=' + encodeURIComponent(TOKEN) + '&sid=' + encodeURIComponent(SID), true);
  x.onload = function(){
    var d = {}; try { d = JSON.parse(x.responseText); } catch(e){}
    if (d.qr) el('qr').src = d.qr;
    var st = d.state || '';
    if (st === 'waiting' || st === 'starting' || st === 'scanned' || st === 'confirmed'
        || st === 'loading_roles' || st === 'ingesting')
      setState('<span class="spin"></span>' + esc(d.state_text || ''));
    else setState(esc(d.state_text || ''), st === 'failed' || st === 'expired');
    if (st === 'choosing' && d.roles && d.roles.length) {
      renderRoles(d.roles); clearInterval(timer); timer = null;
    }
    if (st === 'done' || st === 'failed' || st === 'expired') {
      clearInterval(timer); timer = null;
    }
  };
  x.onerror = function(){ setState('网络错误，正在重试…', true); };
  x.send();
}
function renderRoles(roles){
  var box = el('roles'), h = '';
  for (var i = 0; i < roles.length; i++) {
    var r = roles[i];
    h += '<div class="role" data-id="' + esc(r.roleId) + '"><b>' + esc(r.roleName) + '</b>' +
         '<span>区 ' + esc(r.partition) + ' · Lv' + esc(r.level || '-') + '</span></div>';
  }
  box.innerHTML = h; box.className = 'roles show';
  var items = box.getElementsByClassName('role');
  for (var j = 0; j < items.length; j++) {
    items[j].onclick = function(){ choose(this.getAttribute('data-id')); };
  }
}
function choose(roleId){
  setState('<span class="spin"></span>正在写入后台…');
  var x = new XMLHttpRequest();
  x.open('POST', 'api/choose?k=' + encodeURIComponent(KEY), true);
  x.setRequestHeader('Content-Type','application/json');
  x.onload = function(){
    var d = {}; try { d = JSON.parse(x.responseText); } catch(e){}
    if (d.ok) { el('roles').className = 'roles'; setState('已入库，可以关闭本页了'); }
    else setState('写入失败：' + (d.detail || x.status), true);
  };
  x.onerror = function(){ setState('网络错误', true); };
  x.send(JSON.stringify({ sid: SID, roleId: roleId }));
}
if (!TOKEN) setState('链接无效：缺少 t 参数', true); else open_();
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "wxlogin/1.0"

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def log_message(self, fmt, *args):
        pass

    def _q(self, name, default=""):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        return (qs.get(name) or [default])[0]

    def _path(self):
        p = urllib.parse.urlparse(self.path).path
        for pre in ("/wxlogin",):
            if p.startswith(pre):
                p = p[len(pre):] or "/"
        return p

    def _json_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        p = self._path()
        if p in ("/", "/index.html"):
            tok = self._q("t")
            if not tok or not link_get(tok):
                return self._send(404, info_html("链接无效或已过期", "请回签到后台重新生成微信扫码链接"), "text/html; charset=utf-8")
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if p == "/healthz":
            return self._send(200, json.dumps({"ok": True, "sessions": len(SESSIONS)}))
        if p == "/api/status":
            tok = self._q("t")
            if not link_get(tok):
                return self._send(404, json.dumps({"detail": "链接无效"}))
            sid = self._q("sid")
            sess = SESSIONS.get(sid)
            if not sess:
                return self._send(404, json.dumps({"detail": "会话不存在"}))
            out = {"sid": sess.sid, "state": sess.state,
                   "state_text": STATE_TEXT.get(sess.state, sess.state),
                   "msg": sess.msg, "qr": sess.qr if sess.state in ("waiting", "scanned") else ""}
            if sess.state == "choosing":
                out["roles"] = sess.roles
            if sess.state == "done":
                out["result"] = sess.result
            return self._send(200, json.dumps(out, ensure_ascii=False))
        return self._send(404, json.dumps({"detail": "not found"}))

    def do_POST(self):
        p = self._path()
        if p == "/api/mint":
            if self._q("k") != PAGE_KEY:
                return self._send(403, json.dumps({"detail": "forbidden"}))
            v = mint_link("wx")
            return self._send(200, json.dumps({"ok": True, "token": v["token"],
                                               "url": link_url(v["token"]),
                                               "expires_in": LINK_TTL}))
        if p == "/api/open":
            tok = self._q("t")
            v = link_get(tok)
            if not v:
                return self._send(404, json.dumps({"detail": "链接无效或已过期"}))
            if v["state"] == "used":
                return self._send(409, json.dumps({"detail": "该链接已经用过了，请重新生成"}))
            sid = v.get("sid") or ""
            sess = SESSIONS.get(sid) if sid else None
            if sess and sess.state in ("starting", "waiting", "scanned", "confirmed",
                                       "loading_roles", "choosing", "ingesting"):
                out = {"sid": sess.sid, "state": sess.state, "qr": sess.qr}
                if sess.state == "choosing":
                    out["roles"] = sess.roles
                return self._send(200, json.dumps(out, ensure_ascii=False))
            sess = start_session(tok)
            link_set(tok, state="in_use", sid=sess.sid)
            return self._send(200, json.dumps({"sid": sess.sid, "state": sess.state,
                                               "qr": sess.qr}, ensure_ascii=False))
        if p == "/api/choose":
            if self._q("k") != PAGE_KEY:
                return self._send(403, json.dumps({"detail": "forbidden"}))
            b = self._json_body()
            sid = str(b.get("sid") or "")
            role_id = str(b.get("roleId") or "")
            sess = SESSIONS.get(sid)
            if not sess:
                return self._send(404, json.dumps({"detail": "会话不存在"}))
            if sess.state != "choosing":
                return self._send(409, json.dumps({"detail": "当前状态不可选择：%s" % sess.state}))
            if role_id not in [r["roleId"] for r in sess.roles]:
                return self._send(400, json.dumps({"detail": "角色不在列表中"}))
            sess.chosen = role_id
            sess.updated = time.time()
            log("chosen sid=%s roleId=%s" % (sid, role_id))
            return self._send(200, json.dumps({"ok": True}))
        return self._send(404, json.dumps({"detail": "not found"}))


def info_html(title, msg):
    return ("<!DOCTYPE html><html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>%s</title><style>body{font-family:-apple-system,sans-serif;background:#f5f6f8;"
            "display:flex;align-items:center;justify-content:center;height:100vh;margin:0}"
            "div{background:#fff;padding:28px 24px;border-radius:14px;text-align:center;"
            "box-shadow:0 6px 24px rgba(15,23,42,.08);max-width:340px}"
            "h1{font-size:16px;margin:0 0 8px}p{font-size:13px;color:#6b7280;margin:0;line-height:1.6}"
            "</style></head><body><div><h1>%s</h1><p>%s</p></div></body></html>"
            % (title, title, msg))


def main():
    port = int(CFG.get("WX_PORT") or 8091)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    log("listening on 127.0.0.1:%d (backend=%s)" % (port, BACKEND))
    srv.serve_forever()


if __name__ == "__main__":
    main()
