# -*- coding: utf-8 -*-
"""
火影情报社 · 微信小程序 自动签到 + 每日活跃任务 + 免费奖励领取（单账号）
========================================================================
流程（全部实测通过 2026-12-13）：
  1) 签到        = AMS  iFlowId=1083576（iActivityId=576370，自动发日/周/月奖励）
  2) 每日任务    = ULink Index/taskDone（完成）+ Index/taskLotteryNow（领奖）
  3) 活跃度档位  = ULink Welfare/getTodayActGiftNow（领活跃度奖励）
  4) 福利包      = ULink Welfare/getWelfareStatusNow（查询）+ getWelfareGiftNow（领取）

安全：凭证用 Fernet 加密存储（config/credentials.enc + config/fernet_key），
      日志一律脱敏，登录失效会明确报错、绝不误报成功。
"""
import os
import socket
import sys
import threading
import time
import urllib.parse
from datetime import datetime

import requests
from requests.adapters import TimeoutSauce

import proxy_pool

from crypto_util import decrypt_json, mask

# AMS 请求里的 g_tk 不是按 access_token 算的：小程序 JS 对固定串 "a1b2c3" 做 hash33
# （e=5381; e += (e<<5)+charCode; 取 &0x7fffffff），所以所有账号都是同一常量。
G_TK = 1842395457
DEFAULT_APPID = "1104307008"
DEFAULT_ACCTYPE = "qc"


QQMINI_EXTRA_KEYS = ("ieg_ams_token", "ieg_ams_token_time", "ieg_ams_token_v2", "unionid",
                     "refresh_token", "token_time")


def make_credential(openid, access_token, acctype="qc", appid=DEFAULT_APPID, role=None, extra=None):
    """组装完整凭证（g_tk 固定）。role 可选，带入区服/角色字段。
    acctype=qqmini（QQ 小程序 qq.login 渠道）：access_token 存 ieg_ams_session_token，
    extra 可带 ieg_ams_token / ieg_ams_token_time / ieg_ams_token_v2 / unionid。"""
    cred = {
        "openid": (openid or "").strip(),
        "access_token": (access_token or "").strip(),
        "acctype": (acctype or "qc").strip(),
        "appid": (appid or DEFAULT_APPID).strip(),
        "g_tk": G_TK,
    }
    for k in QQMINI_EXTRA_KEYS:
        if extra and extra.get(k) not in (None, ""):
            cred[k] = str(extra[k]).strip()
    if role:
        for k in ("area", "platId", "partition", "roleId", "roleName"):
            if role.get(k) not in (None, ""):
                cred[k] = str(role[k])
    return cred

WX_APPID = "wx82dd7436af5db835"   # 微信网页扫码（hyrz 官网 wx_appid）


def wx_refresh_credential(cred, force=False, min_age_hours=12, account_id=None):
    """微信渠道（acctype=wx）用 refresh_token 换新的 access_token。

    微信 access_token 只有 24h，refresh_token 30 天；刷新后旧 token 立刻作废，
    所以刷新成功必须把新凭证写回数据库（调用方负责落库）。
    返回 (cred, changed, err)：changed=True 表示凭证已更新。
    """
    if (cred.get("acctype") or "") != "wx":
        return cred, False, ""
    rt = (cred.get("refresh_token") or "").strip()
    if not rt:
        return cred, False, "缺少 refresh_token"
    now = int(time.time())
    try:
        age = now - int(cred.get("token_time") or 0)
    except Exception:
        age = 10 ** 9
    if not force and age < min_age_hours * 3600:
        return cred, False, ""
    params = {"appid": cred.get("appid") or WX_APPID, "grant_type": "refresh_token",
              "refresh_token": rt}
    overall_deadline = time.monotonic() + max(0.01, float(HTTP_TIMEOUT))
    try:
        session = requests.Session()
        session.trust_env = False
        response = None
        timer = None
        try:
            proxies, budget, deadline = _request_guard(account_id, overall_deadline)
            response = session.get("https://api.weixin.qq.com/sns/oauth2/refresh_token",
                                   params=params, proxies=proxies, timeout=_budget_timeout(budget),
                                   allow_redirects=False, stream=True)
            if 300 <= response.status_code < 400:
                raise proxy_pool.ProxyTransportError("RedirectRejected")
            timer = threading.Timer(max(0.0, deadline - time.monotonic()),
                                    _abort_response, (response,))
            timer.daemon = True
            timer.start()
            j = _read_deadline_response(response, deadline)
        finally:
            if timer is not None:
                timer.cancel()
            if response is not None:
                close = getattr(response, "close", None)
                if close:
                    close()
            session.close()
    except Exception as e:
        return cred, False, "刷新请求失败: %s" % proxy_pool.safe_exc(e)
    if not isinstance(j, dict):
        return cred, False, "刷新失败: 响应不是 JSON 对象"
    if j.get("errcode"):
        return cred, False, "刷新失败 %s %s" % (j.get("errcode"), j.get("errmsg"))
    new = dict(cred)
    new["access_token"] = j.get("access_token") or cred.get("access_token")
    new["refresh_token"] = j.get("refresh_token") or rt
    new["openid"] = j.get("openid") or cred.get("openid")
    new["token_time"] = str(now)
    return new, True, ""


# Windows 控制台强制 UTF-8，避免中文乱码
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
KEY_PATH = os.path.join(BASE_DIR, "config", "fernet_key")
ENC_PATH = os.path.join(BASE_DIR, "config", "credentials.enc")

# AMS 签到活动
I_ACTIVITY_ID = "576370"
I_FLOW_QUERY_ROLE = "1143943"      # 查角色列表
I_FLOW_SUBMIT_ROLE = "1143989"     # 提交角色（需 md5str/checkparam，一次性）
I_FLOW_CHECKIN_STATUS = "1083547"  # 查签到状态
I_FLOW_DO_SIGN = "1083576"         # 执行签到（逆向自 utils/apis.js exports.newSignin）
I_FLOW_BIND_INFO = "1143990"       # getBind：查该登录态已绑定的游戏角色（qqmini/qq 渠道用）

# ULink 活动
I_ACT_ID = "8265"
S_APP_ID = "ULINK-AKKJ-784060"

# 可接口化任务（顺序即执行顺序）：
#   前 7 个由 Index/taskDone 直接完成；
#   readArticle / like 由真实接口行为完成（Ugc/articleDetail 阅读、User/doLike 点赞），
#   不再依赖 taskDone（服务端按真实 API 行为判定）。
TASKDONE_TASKS = ["dynamicArticle", "goldHelper", "scrollRecord",
                  "actCalendar", "wallpaper", "ninja", "guestInfo"]
CONTENT_TASKS = ["readArticle", "like"]
AUTO_TASKS = TASKDONE_TASKS + CONTENT_TASKS
# 需人工 / 游戏内 / 需额外参数（不自动完成）
MANUAL_TASKS = ["duel", "active", "phone"]

# 代理：本地开发走 FlClash(127.0.0.1:7890)，服务器直连则设 HYRZ_PROXY 为空或不设置
_proxy_url = os.environ.get("HYRZ_PROXY", "").strip()
PROXY = {"https": _proxy_url, "http": _proxy_url} if _proxy_url else None

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/144.0.0.0 Safari/537.36 MicroMessenger/7.0.20.1781(0x6700143B) NetType/WIFI "
      "MiniProgramEnv/Windows WindowsWechat/WMPF WindowsWechat(0x63090a13) "
      "UnifiedPCWindowsWechat(0xf254210b) XWEB/26318")
REFERER = "https://servicewechat.com/wxc47b57c32a7fe64b/244/page-frame.html"
HOSTSIGN = ("{\"noncestr\":\"e42301799aec2cc949153f72edf189e9\","
            "\"timestamp\":1797083923,"
            "\"signature\":\"ad6bd0a0edf807080c4019dd97276b0608b45c73\"}")

ULINK_PATH = "/app/7335/1824be56cbeb29e7/index.php"
ULINK_BASE = "https://ulinkact.game.qq.com" + ULINK_PATH
AMS_BASE = "https://x8m8.ams.game.qq.com/ams/ame/amesvr"

# Cloudflare Worker 反向代理（ULink 任务/福利专用）：
# 解决部分海外部署到大陆线路不通。设置 ULINK_PROXY_URL 后，ULink 请求改走 Worker；
# ULINK_PROXY_KEY 为 Worker 鉴权密钥头（与 Worker 的 PROXY_SECRET 一致）。
# 未设置 ULINK_PROXY_URL 时，仍直连 ulinkact（本地开发/大陆服务器场景）。
ULINK_PROXY_URL = os.environ.get("ULINK_PROXY_URL", "").strip().rstrip("/")
ULINK_PROXY_KEY = os.environ.get("ULINK_PROXY_KEY", "").strip()

# 由配置中心热更新（config_store.apply）
HTTP_TIMEOUT = 25
HTTP_RETRIES = 1

# 礼包 ID → 名称（逆向自 pages/welfaresite 的礼包配置 l={...}），台账展示用
GIFT_NAMES = {
    "2590087": "月累计签到1天礼包",
    "2758804": "月累计签到5天礼包",
    "2758805": "月累计签到10天礼包",
    "2758806": "月累计签到15天礼包",
    "2758809": "日签到必得礼包",
    "2758810": "金币*88",
    "2758821": "随机A忍体验卡",
    "2758822": "随机3级勾玉",
    "2758823": "随机秘卷碎片",
    "2758829": "轮回石",
    "2758830": "忍玉",
    "2758832": "声望",
    "2758833": "铜币",
    "5753969": "周签到第1天",
    "5753994": "周签到第3天",
    "5754007": "周签到第4天",
    "5754020": "周签到第5天",
    "5754033": "周签到第6天",
    "5754046": "周签到第7天",
    "5754065": "周签到第2天",
    "2759065": "日签到时光逆转卡",
}


def gift_name(package_id):
    return GIFT_NAMES.get(str(package_id or "").strip(), "礼包%s" % package_id)
EAS = ("eas_url=http%3A%2F%2Fwechatmini.qq.com%2F-%2F-%2F"
       "&eas_refer=http%3A%2F%2Fwechatmini.qq.com%2F-%2F-%2F&e_code=0")

# 登录失效判定：这些 sMsg / 返回码 = 凭证过期或失效
LOGIN_EXPIRED_MARKERS = ("登录态失效", "请先登录", "重新登录", "登录已过期",
                         "needQcLogin", "登录失效", "token已过期", "凭证")
LOGIN_EXPIRED_CODES = {-1, 101, -111, -110, -100, "101", "-1", "-111", "-110"}


def is_login_expired(j):
    """判断响应是否为登录态失效（避免把失效误报为成功）。"""
    if not isinstance(j, dict):
        return False
    # 顶层 iRet / ret
    for k in ("iRet", "ret", "code"):
        v = j.get(k)
        if v in LOGIN_EXPIRED_CODES:
            # ret=-1 也可能是一般错误，需结合 sMsg 再定；101/-111 基本是登录态
            if v in (101, "101", -111, "-111", -110, "-110"):
                return True
    mr = j.get("modRet")
    if isinstance(mr, dict):
        if mr.get("ret") in (101, "101", -1, "-1"):
            # AMS 的 -1 通常伴随 sMsg
            pass
    # 文本命中
    text = " ".join(str(x) for x in (
        j.get("sMsg"), j.get("msg"), j.get("jData"),
        (j.get("modRet") or {}).get("sMsg") if isinstance(j.get("modRet"), dict) else "",
    ))
    return any(m in text for m in LOGIN_EXPIRED_MARKERS)


def load_config():
    if not (os.path.exists(KEY_PATH) and os.path.exists(ENC_PATH)):
        raise SystemExit(
            "缺少加密凭据 config/fernet_key 与 config/credentials.enc；"
            "请先用 gen_config.py 生成。")
    return decrypt_json(KEY_PATH, ENC_PATH)


_MIN_REQUEST_BUDGET = 0.01


def _request_guard(account_id, overall_deadline):
    """每次真正出站前续租，并把本次尝试截止点收紧到 min(总预算, 租约到期)。"""
    proxies = proxy_pool.proxies_for_request(account_id)
    lease_deadline = getattr(proxies, "deadline_monotonic", None)
    deadline = overall_deadline if lease_deadline is None else min(overall_deadline, lease_deadline)
    remaining = deadline - time.monotonic()
    if remaining <= _MIN_REQUEST_BUDGET:
        raise TimeoutError("request deadline exceeded")
    return proxies, remaining, deadline


def _budget_timeout(remaining):
    """urllib3 total 超时：连接耗时计入同一预算，避免 connect+read 各吃一份。"""
    return TimeoutSauce(connect=remaining, read=remaining, total=remaining)


def _abort_response(response):
    """看门狗：到硬截止点主动 shutdown/关闭底层连接，打断慢速滴流读取。"""
    try:
        raw = getattr(response, "raw", None)
        fp = getattr(raw, "_fp", None)
        sock = None
        for obj in (fp, getattr(fp, "fp", None), getattr(getattr(fp, "fp", None), "raw", None)):
            sock = getattr(obj, "_sock", None) or getattr(obj, "sock", None)
            if sock is not None:
                break
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
    except Exception:
        pass
    try:
        response.close()
    except Exception:
        pass


def _read_deadline_response(response, deadline):
    """流式读取到内存，但任何一次阻塞读取都受租约/总预算的看门狗约束。"""
    chunks = []
    iterator_factory = getattr(response, "iter_content", None)
    if iterator_factory is not None:
        it = iter(iterator_factory(chunk_size=8192))
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError("response deadline exceeded")
            try:
                chunk = next(it)
            except StopIteration:
                break
            if time.monotonic() > deadline:
                raise TimeoutError("response deadline exceeded")
            if chunk:
                chunks.append(chunk)
        raw = b"".join(chunks)
        try:
            # requests.Response.json()/text 从已消费的 _content 解析，绝不触发第二次网络读取。
            response._content = raw
            response._content_consumed = True
        except Exception:
            pass
    if time.monotonic() > deadline:
        raise TimeoutError("response deadline exceeded")
    try:
        return response.json()
    except Exception:
        try:
            return response.text
        except Exception:
            if iterator_factory is not None:
                return raw.decode("utf-8", errors="replace")
            return ""


class HyrzClient:
    def __init__(self, cfg, account_id=None):
        self.cfg = cfg
        self.account_id = account_id
        self.s = requests.Session()
        # 禁止 netrc/环境代理/no_proxy 绕过显式代理，也禁止连接复用使绑定漂移。
        self.s.trust_env = False

    # ---------- 通用请求 ----------
    def _cookie(self, ulink=False):
        """登录态 Cookie。qqmini 渠道 AMS 与 ULink 的字段顺序不同（均逆向自小程序代码）。"""
        c = self.cfg
        acc = c.get("acctype") or "qc"
        # 微信内导入（wxmini）与 QQ 小程序（qqmini）的 cookie 结构一致，仅 acctype 不同
        if acc not in ("qqmini", "wxmini"):
            return ("openid=%s; acctype=%s; appid=%s; access_token=%s"
                    % (c["openid"], acc, c["appid"], c["access_token"]))
        if not ulink:
            return ("openid=%s; acctype=%s; appid=%s; ieg_ams_session_token=%s; ieg_ams_token=%s; "
                    "ieg_ams_token_time=%s"
                    % (c["openid"], acc, c["appid"], c["access_token"],
                       c.get("ieg_ams_token", ""), c.get("ieg_ams_token_time", "")))
        return ("ieg_ams_session_token=%s;ieg_ams_token=%s;ieg_ams_token_time=%s;ieg_ams_token_v2=%s;"
                "unionid=%s;openid=%s;appid=%s;acctype=%s"
                % (c["access_token"], c.get("ieg_ams_token", ""), c.get("ieg_ams_token_time", ""),
                   c.get("ieg_ams_token_v2", ""), c.get("unionid", ""), c["openid"], c["appid"], acc))

    def _headers(self, ulink=False):
        return {
            "Cookie": self._cookie(ulink),
            "User-Agent": UA,
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": REFERER,
            "xweb_xhr": "1",
            "Accept": "*/*",
            "x-wechat-hostsign": HOSTSIGN,
        }

    def _post(self, url, body, extra_headers=None, ulink=False):
        """POST 并解析 JSON；每次尝试重新校验租约，总耗时不超过 HTTP_TIMEOUT。

        禁止自动重定向（302 会带 Cookie 重放 / 跳出代理）；响应流式受租约到期与总预算的
        看门狗约束。网络异常只在总预算尚有余量时重试，最终异常上抛由调用方判定。
        """
        headers = self._headers(ulink)
        if extra_headers:
            headers.update(extra_headers)
        if self.account_id is None:
            raise proxy_pool.ProxyRequiredError("HyrzClient 缺少 account_id，已拒绝直连")
        if not str(url).lower().startswith(("https://", "http://")):
            raise proxy_pool.ProxyError("只允许 HTTP(S) 请求")
        retries = max(0, int(HTTP_RETRIES))
        overall_deadline = time.monotonic() + max(0.01, float(HTTP_TIMEOUT))
        last_exc = None
        for attempt in range(retries + 1):
            if overall_deadline - time.monotonic() <= _MIN_REQUEST_BUDGET:
                if last_exc is not None:
                    break
                raise proxy_pool.ProxyTransportError("TimeoutError")
            # 每次重试重新校验租约与已绑代理，绝不回退直连。
            try:
                proxies, budget, deadline = _request_guard(self.account_id, overall_deadline)
            except TimeoutError:
                if last_exc is not None:
                    break
                raise proxy_pool.ProxyTransportError("TimeoutError")
            response = None
            timer = None
            try:
                response = self.s.post(url, data=body, headers=headers, proxies=proxies,
                                       timeout=_budget_timeout(budget), allow_redirects=False, stream=True)
                if 300 <= response.status_code < 400:
                    raise proxy_pool.ProxyTransportError("RedirectRejected")
                timer = threading.Timer(max(0.0, deadline - time.monotonic()),
                                        _abort_response, (response,))
                timer.daemon = True
                timer.start()
                return response.status_code, _read_deadline_response(response, deadline)
            except proxy_pool.ProxyError:
                raise
            except (requests.exceptions.RequestException, TimeoutError, OSError) as e:
                # requests 异常的文本可能包含完整 URL；只保留类型，避免参数/凭据进日志。
                last_exc = proxy_pool.ProxyTransportError(proxy_pool.safe_exc(e))
                if attempt < retries:
                    remaining = overall_deadline - time.monotonic() - _MIN_REQUEST_BUDGET
                    if remaining <= 0:
                        break
                    time.sleep(min(1.5 * (attempt + 1), remaining))
            finally:
                if timer is not None:
                    timer.cancel()
                if response is not None:
                    close = getattr(response, "close", None)
                    if close:
                        close()
        raise last_exc

    # ---------- AMS 签到 ----------
    def role_list(self):
        """AMS iFlowId=1143943（getRecentLoginArea）：查询该登录态下所有区服角色。
        纯查询、无绑定副作用。返回 (status, raw_json, roles)，roles 为规范化列表。"""
        url = (AMS_BASE + "?ameVersion=0.3&sServiceType=hyrz&iActivityId=%s&game=hyrz&%s"
               % (I_ACTIVITY_ID, EAS))
        body = ("iActivityId=%s&iFlowId=%s&sOpenid=%s&openId=%s&g_tk=%s"
                % (I_ACTIVITY_ID, I_FLOW_QUERY_ROLE, self.cfg["openid"],
                   self.cfg["openid"], self.cfg["g_tk"]))
        s, j = self._post(url, body)
        roles = []
        if isinstance(j, dict):
            mr = j.get("modRet") or {}
            for r in (mr.get("jData") or {}).get("recentRoleList") or []:
                roles.append({
                    "platId": str(r.get("PlatId", "")),
                    "area": str(r.get("AreaId", "")),
                    "partition": str(r.get("Partition", "")),
                    "roleId": str(r.get("Gid", "")),
                    "roleName": urllib.parse.unquote(str(r.get("CharacName", ""))),
                    "level": str(r.get("Level", "")),
                    "lastLoginTime": int(r.get("LastLoginTime") or 0),
                })
            roles.sort(key=lambda x: x["lastLoginTime"], reverse=True)
        if not roles:
            # QQ 扫码登录态（acctype=qqmini/qq）没有 recentRoleList，改查已绑定角色
            s2, j2, roles = self.bound_role()
            if roles:
                return s2, j2, roles
        return s, j, roles

    def bound_role(self):
        """AMS iFlowId=1143990（getBind）：查询该登录态已绑定的游戏角色。
        QQ 扫码渠道（qqmini/qq）专用——这类登录态下 1143943 返回 recentRoleList 为空，
        但 getBind 能拿到绑定角色（FroleId/FroleName/Farea/FPartition/FplatId）。
        返回 (status, raw_json, roles)，roles 结构同 role_list()。"""
        url = (AMS_BASE + "?ameVersion=0.3&sServiceType=hyrz&iActivityId=%s&game=hyrz&%s"
               % (I_ACTIVITY_ID, EAS))
        body = ("iActivityId=%s&iFlowId=%s&sOpenid=%s&openId=%s&g_tk=%s"
                % (I_ACTIVITY_ID, I_FLOW_BIND_INFO, self.cfg["openid"],
                   self.cfg["openid"], self.cfg["g_tk"]))
        s, j = self._post(url, body)
        roles = []
        if isinstance(j, dict):
            mr = j.get("modRet") or {}
            d = (mr.get("jData") or {}).get("data") or {}
            if isinstance(d, dict) and str(d.get("FroleId") or "").strip():
                roles.append({
                    "platId": str(d.get("FplatId", "")),
                    "area": str(d.get("Farea", "")),
                    "partition": str(d.get("FPartition", "") or d.get("FareaName", "")),
                    "roleId": str(d.get("FroleId", "")),
                    "roleName": urllib.parse.unquote(str(d.get("FroleName", ""))),
                    "level": str(d.get("FroleLevel", "")),
                    "lastLoginTime": 0,
                    "checkparam": str(d.get("Fcheckparam", "")),
                    "md5str": str(d.get("Fmd5str", "")),
                })
        return s, j, roles

    def _role_params(self):
        """把配置里的角色拼成 AMS 请求参数（&area=..&platId=..&partition=..&roleId=..），
        未配置角色时返回空串（旧单账号纯 openid 签到仍可用）。"""
        if not str(self.cfg.get("roleId") or "").strip():
            return ""
        return "&" + self._role_body()

    def ams_checkin_status(self):
        """查询签到状态（iFlowId=1083547）。"""
        url = (AMS_BASE + "?ameVersion=0.3&sServiceType=hyrz&iActivityId=%s&game=hyrz&%s"
               % (I_ACTIVITY_ID, EAS))
        body = ("iActivityId=%s&iFlowId=%s&sOpenid=&openId=&g_tk=%s"
                % (I_ACTIVITY_ID, I_FLOW_CHECKIN_STATUS, self.cfg["g_tk"]))
        return self._post(url, body)

    def sign(self):
        """执行签到（iFlowId=1083576）。已签返回 ret=100012「今日已签到」，幂等安全。"""
        url = (AMS_BASE + "?ameVersion=0.3&sServiceType=hyrz&iActivityId=%s&game=hyrz&%s"
               % (I_ACTIVITY_ID, EAS))
        body = ("iActivityId=%s&iFlowId=%s&sOpenid=%s&openId=%s&g_tk=%s%s"
                % (I_ACTIVITY_ID, I_FLOW_DO_SIGN,
                   self.cfg["openid"], self.cfg["openid"], self.cfg["g_tk"],
                   self._role_params()))
        return self._post(url, body)

    # ---------- ULink 福利 / 任务 ----------
    def _ulink(self, route, extra_body):
        # 设置 ULINK_PROXY_URL 时改走 Cloudflare Worker（带密钥头），否则直连 ulinkact
        base = (ULINK_PROXY_URL + ULINK_PATH) if ULINK_PROXY_URL else ULINK_BASE
        url = (base + "?route=%s&iActId=%s&sAppId=%s&game=hyrz&%s"
               % (route, I_ACT_ID, S_APP_ID, EAS))
        extra_headers = {"X-Proxy-Key": ULINK_PROXY_KEY} if ULINK_PROXY_URL else None
        return self._post(url, extra_body, extra_headers=extra_headers, ulink=True)

    def _role_body(self):
        return ("area=%s&platId=%s&partition=%s&roleId=%s"
                % (self.cfg["area"], self.cfg["platId"],
                   self.cfg["partition"], self.cfg["roleId"]))

    def today_act_info(self):
        """今日任务列表（含积分任务 integralTaskList / 活跃度档位 task）。"""
        body = ("%s&iActId=%s&sAppId=%s&g_tk=%s"
                % (self._role_body(), I_ACT_ID, S_APP_ID, self.cfg["g_tk"]))
        return self._ulink("Welfare/getTodayActInfo", body)

    def task_done(self, index):
        """完成任务（Index/taskDone）。"""
        body = ("index=%s&iActId=%s&sAppId=%s&g_tk=%s"
                % (index, I_ACT_ID, S_APP_ID, self.cfg["g_tk"]))
        return self._ulink("Index/taskDone", body)

    def article_list(self, page=1, page_size=10):
        """帖子列表（Ugc/articleList）：用于找可阅读/可点赞的帖子。"""
        body = ("page=%s&pageSize=%s&format=1,2,3,4,5&%s&iActId=%s&sAppId=%s&g_tk=%s"
                % (page, page_size, self._role_body(), I_ACT_ID, S_APP_ID, self.cfg["g_tk"]))
        return self._ulink("Ugc/articleList", body)

    def article_detail(self, content_id):
        """帖子详情（Ugc/articleDetail）：阅读 1 个帖子，服务端据此判定 readArticle。"""
        body = ("contentId=%s&%s&iActId=%s&sAppId=%s&g_tk=%s"
                % (content_id, self._role_body(), I_ACT_ID, S_APP_ID, self.cfg["g_tk"]))
        return self._ulink("Ugc/articleDetail", body)

    def do_like(self, content_id, op=1, content_type="ugc_article"):
        """点赞/取消点赞（User/doLike）：op=1 点赞、op=0 取消，服务端据此判定 like。"""
        body = ("contentId=%s&op=%s&contentType=%s&%s&iActId=%s&sAppId=%s&g_tk=%s"
                % (content_id, op, content_type, self._role_body(), I_ACT_ID, S_APP_ID,
                   self.cfg["g_tk"]))
        return self._ulink("User/doLike", body)

    def user_lucky_draw(self):
        """活跃度积分抽奖（Welfare/userLuckyDraw）：消耗 100 情报积分抽一次。"""
        body = ("%s&iActId=%s&sAppId=%s&g_tk=%s"
                % (self._role_body(), I_ACT_ID, S_APP_ID, self.cfg["g_tk"]))
        return self._ulink("Welfare/userLuckyDraw", body)

    def claim_task_reward(self, index):
        """领取任务奖励（Index/taskLotteryNow）。"""
        body = ("index=%s&%s&iActId=%s&sAppId=%s&g_tk=%s"
                % (index, self._role_body(), I_ACT_ID, S_APP_ID, self.cfg["g_tk"]))
        return self._ulink("Index/taskLotteryNow", body)

    def claim_act_tier(self, index):
        """领取活跃度档位奖励（Welfare/getTodayActGiftNow）。"""
        body = ("index=%s&%s&iActId=%s&sAppId=%s&g_tk=%s"
                % (index, self._role_body(), I_ACT_ID, S_APP_ID, self.cfg["g_tk"]))
        return self._ulink("Welfare/getTodayActGiftNow", body)

    def welfare_status(self):
        """福利包状态（Welfare/getWelfareStatusNow）。"""
        body = ("%s&iActId=%s&sAppId=%s&g_tk=%s"
                % (self._role_body(), I_ACT_ID, S_APP_ID, self.cfg["g_tk"]))
        return self._ulink("Welfare/getWelfareStatusNow", body)

    def welfare_gift(self, index):
        """领取福利包（Welfare/getWelfareGiftNow）。"""
        body = ("index=%s&%s&iActId=%s&sAppId=%s&g_tk=%s"
                % (index, self._role_body(), I_ACT_ID, S_APP_ID, self.cfg["g_tk"]))
        return self._ulink("Welfare/getWelfareGiftNow", body)


# ---------- 运行辅助 ----------
def _ams_ok(j):
    # ret=0 签到成功；ret=100012 今日已签到（幂等，视为成功）
    mr = (j.get("modRet") or {}) if isinstance(j, dict) else {}
    return mr.get("ret") in (0, "0", 100012, "100012")


def _ulink_ok(j):
    return isinstance(j, dict) and j.get("iRet") == 0


def _report(action, j, ok_checker):
    """统一打印：成功显示 sMsg/jData，失败判断登录失效并醒目提示。"""
    if ok_checker(j):
        jd = j.get("jData") or j.get("modRet", {}).get("jData")
        s = j.get("sMsg") or j.get("modRet", {}).get("sMsg")
        print("  [OK] %s -> %s  %s" % (action, s, _short(jd)))
        return True
    if is_login_expired(j):
        print("  [登录失效!] %s -> %s  ⚠️ 凭证已过期，请重新抓取 token 后更新 config/credentials.enc"
              % (action, j.get("sMsg") or j.get("modRet", {}).get("sMsg")))
        return False
    print("  [失败] %s -> %s  %s" % (action,
          j.get("sMsg") or j.get("modRet", {}).get("sMsg"), _short(j)))
    return False


def _short(x):
    s = str(x)
    return s if len(s) <= 120 else s[:120] + "..."


def run_daily(cfg=None):
    cfg = cfg or load_config()
    with proxy_pool.system_lease():
        return _run_daily_with_client(cfg)


def _run_daily_with_client(cfg):
    c = HyrzClient(cfg, account_id=0)
    who = "%s(区%s/%s)" % (cfg["roleName"], cfg["partition"], cfg["platId"])
    print("[%s] 火影情报社 · 每日任务开始 | 账号=%s | openid=%s"
          % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), who, mask(cfg["openid"])))

    # 1) 执行签到（AMS，自动完成 sign 任务 + 发日/周/月奖励）
    code, j = c.sign()
    _report("执行签到", j, _ams_ok)

    # 2) 查询任务列表
    code, j = c.today_act_info()
    if not _ulink_ok(j):
        if is_login_expired(j):
            print("  [登录失效!] 任务列表查询失败，终止。")
            return
        print("  [失败] 任务列表查询异常:", _short(j))
        return
    jd = j.get("jData", {})
    integral = jd.get("actIntegral", 0)
    print("  当前活跃积分=%s" % integral)

    # 3) 完成 + 领取可接口化任务
    task_list = jd.get("integralTaskList", [])
    done_map = {t.get("index"): t for t in task_list}
    for idx in TASKDONE_TASKS:
        t = done_map.get(idx)
        if not t:
            continue
        if t.get("curDone") == 0:
            time.sleep(1.2)
            _, jj = c.task_done(idx)
            _report("完成任务[%s %s]" % (idx, t.get("name")), jj, _ulink_ok)
        if done_map[idx].get("leftQual", 0) > 0 and done_map[idx].get("curDone", 0) > 0:
            time.sleep(1.2)
            _, jj = c.claim_task_reward(idx)
            _report("领取任务奖励[%s %s]" % (idx, t.get("name")), jj, _ulink_ok)

    # sign 任务由签到自动完成，只领奖
    t = done_map.get("sign")
    if t and t.get("leftQual", 0) > 0 and t.get("curDone", 0) > 0:
        time.sleep(1.2)
        _, jj = c.claim_task_reward("sign")
        _report("领取任务奖励[sign 今日签到]", jj, _ulink_ok)

    # 4) 领取活跃度档位奖励（按当前积分判断）
    for tier in (jd.get("task") or []):
        idx = tier.get("index")
        target = tier.get("target", 0)
        if integral >= target and tier.get("leftQual", 0) > 0:
            time.sleep(1.2)
            _, jj = c.claim_act_tier(idx)
            _report("领取活跃度奖励[%s, 需%d积分]" % (tier.get("name"), target), jj, _ulink_ok)

    # 5) 福利包（仅免费项；充值/消耗类跳过）
    code, j = c.welfare_status()
    if _ulink_ok(j):
        jd2 = j.get("jData", {})
        items = jd2 if isinstance(jd2, list) else []
        for it in items:
            idx = it.get("index")
            # 跳过充值类（play）等非免费项——此处保守：只领 curDone>0 且 leftQual>0 且无 jumpUrl 充值链接
            if it.get("jumpUrl"):
                continue
            if it.get("leftQual", 0) > 0 and it.get("curDone", 0) > 0:
                time.sleep(1.2)
                _, jj = c.welfare_gift(idx)
                _report("领取福利包[%s]" % it.get("name"), jj, _ulink_ok)

    print("[%s] 每日任务结束" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))


if __name__ == "__main__":
    run_daily()
