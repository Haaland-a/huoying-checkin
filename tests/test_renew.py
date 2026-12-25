# -*- coding: utf-8 -*-
"""离线回归：多 QQ 续期（后台 ingest 三方核对 + 123 侧按归属分组/回执/重试告警）。

运行：python tools/test_renew.py
不联网；AMS 插件、后台和告警 HTTP 均为内存桩。
"""
import inspect
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

from cryptography.fernet import Fernet
from fastapi import HTTPException

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
tmp = tempfile.mkdtemp(prefix="renewtest_")
os.environ["HYRZ_DB"] = os.path.join(tmp, "t.db")
os.environ["HYRZ_INGEST_KEY"] = "test-ingest-key"
os.environ["HYRZ_RENEW_MIN_AGE_HOURS"] = "6"
os.environ["FERNET_KEY"] = Fernet.generate_key().decode()
os.environ["HYRZ_QQLOGIN_CONF"] = os.path.join(tmp, "qqlogin.env")

import db
db.init_db()
import checkin
import main

# Offline fixture: ingest now acquires a real system proxy lease before calling
# HyrzClient. This test replaces the client with FakeClient and must not touch
# the network or depend on a configured proxy.
import contextlib
main.proxy_pool.system_lease = lambda wait=0: contextlib.nullcontext()

CN = timezone(timedelta(hours=8))
U1, U2, U3 = "100010001", "100010002", "100010003"
OID1, OID2 = "OPENID_RENEW_ONE", "OPENID_RENEW_TWO"
H1, H2 = db.openid_hash(OID1), db.openid_hash(OID2)
R1, R2, R3, R4, R5 = ("90000000002", "90000000003", "90000000004",
                       "90000000005", "90000000006")
ROLES = [
    {"roleId": rid, "roleName": "角色" + rid[-2:], "level": "131", "area": "2",
     "platId": "1", "partition": "4585"}
    for rid in (R1, R2, R3, R4, R5)
]


class FakeClient(object):
    def __init__(self, cred, account_id=0, **kwargs):
        self.cred = cred
        self.account_id = account_id

    def role_list(self):
        return 0, {"modRet": {"ret": 0}}, [dict(x) for x in ROLES]


checkin.HyrzClient = FakeClient
main.checkin.HyrzClient = FakeClient


class Req(object):
    def __init__(self, key="test-ingest-key"):
        self.headers = {"x-ingest-key": key}
        self.client = type("Client", (), {"host": "127.0.0.1"})()


def ts_ago(hours):
    return (datetime.now(CN) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def make_account(openid, rid, uin, age_hours=1, enabled=1, invalid=0,
                 platform="qqmini", prefix="tok-old"):
    cred = checkin.make_credential(
        openid, prefix, platform if platform != "qc" else "qc", "1112027241",
        role=next((x for x in ROLES if x["roleId"] == rid), None),
        extra={"ieg_ams_token": "a", "ieg_ams_token_time": "1", "ieg_ams_token_v2": "v"})
    aid = db.create_account({
        "remark": "测试" + rid[-2:], "platform": platform, "qq_uin": uin,
        "area": "2", "platId": "1", "partition": "4585", "roleId": rid,
        "roleName": "角色" + rid[-2:], "credential": cred, "enabled": enabled})
    conn = db.get_conn()
    conn.execute("UPDATE accounts SET openid_hash=?, token_issued_at=?, login_invalid=? WHERE id=?",
                 (db.openid_hash(openid), ts_ago(age_hours), invalid, aid))
    conn.commit()
    conn.close()
    return aid


def set_acc(aid, age_hours=None, enabled=None, invalid=None, rid=None, uin=None):
    sets, args = [], []
    if age_hours is not None:
        sets.append("token_issued_at=?"); args.append(ts_ago(age_hours))
    if enabled is not None:
        sets.append("enabled=?"); args.append(enabled)
    if invalid is not None:
        sets.append("login_invalid=?"); args.append(invalid)
    if rid is not None:
        sets.append("roleId=?"); args.append(rid)
    if uin is not None:
        sets.append("qq_uin=?"); args.append(uin)
    conn = db.get_conn()
    conn.execute("UPDATE accounts SET " + ", ".join(sets) + " WHERE id=?", args + [aid])
    conn.commit()
    conn.close()


def call_ingest(body):
    req = Req()
    return main.api_account_ingest(main.IngestBody(**body), req)


def renew_body(aid, **kw):
    body = {"openid": OID1, "access_token": "tok-new", "acctype": "qqmini",
            "appid": "1112027241", "renew": True, "qq_uin": U1,
            "renew_account_ids": [aid]}
    body.update(kw)
    return body


def token_of(aid):
    return db.get_account_credential(aid)["access_token"]


def expect_400(body):
    try:
        call_ingest(body)
    except HTTPException as e:
        assert e.status_code == 400, e
        return
    raise AssertionError("应返回 400: %r" % (body,))


# ================= 后台：新鲜跳过 / 手动 force / 失效账号 =================
A = make_account(OID1, R1, U1, age_hours=1, prefix="tok-old")
t0 = db.get_account(A)["token_issued_at"]
r = call_ingest(renew_body(A, access_token="tok-skip"))
assert r["ok"] and r["renew"] and not r["renewed"] and r["skipped"][0]["code"] == "fresh", r
assert token_of(A) == "tok-old" and db.get_account(A)["token_issued_at"] == t0
expect_400(renew_body(A, qq_uin=""))
expect_400(renew_body(A, renew_account_ids=[]))
expect_400(renew_body(A, renew_account_ids=[0, -1]))
expect_400(renew_body(A, acctype="qc"))
print("T01 新鲜跳过 + 合同校验 OK")

# 新鲜但被标记失效：必须进入待续期，且无需 force 直接换票清标记。
set_acc(A, age_hours=1, invalid=1)
n = main.api_accounts_renew_need(Req())
assert n["needed"] == 1 and n["accounts"][0]["id"] == A and n["accounts"][0]["login_invalid"] == 1, n
assert n["accounts"][0]["qq_uin"] == U1
r = call_ingest(renew_body(A, access_token="tok-revived"))
assert r["ok"] and [x["id"] for x in r["renewed"]] == [A], r
assert token_of(A) == "tok-revived" and db.get_account(A)["login_invalid"] == 0
assert db.get_account(A)["token_issued_at"] != t0
print("T02 新鲜失效账号立即续期 OK")

# force：同样新鲜，不带 force 跳过，带 force 成功。
set_acc(A, age_hours=1, invalid=0)
assert main.api_accounts_renew_need(Req())["needed"] == 0
assert main.api_accounts_renew_need(Req(), force=True)["needed"] == 1
r = call_ingest(renew_body(A, access_token="tok-force", force=True))
assert r["ok"] and len(r["renewed"]) == 1 and token_of(A) == "tok-force", r
print("T03 force 仅由受鉴权的手动入口开启 OK")

# 到期普通续期、凭证字段更新与成功日志。
set_acc(A, age_hours=7, invalid=0)
n = main.api_accounts_renew_need(Req())
assert n["needed"] == 1 and n["accounts"][0]["age_hours"] >= 6, n
r = call_ingest(renew_body(A, access_token="tok-normal", remark="角色R1",
                          ieg_ams_token="b", ieg_ams_token_time="2", ieg_ams_token_v2="v2"))
assert r["ok"] and [x["id"] for x in r["renewed"]] == [A], r
c = db.get_account_credential(A)
assert c["access_token"] == "tok-normal" and c["ieg_ams_token"] == "b"
renew_logs, _ = db.list_logs(account_id=A, limit=20)
assert any(x["action"] == "凭证续期" and x["result"] == "success" for x in renew_logs)
print("T04 到期正常续期 OK")

# ================= 后台：逐账号三方核对与隔离 =================
set_acc(A, age_hours=7, invalid=0)
before = token_of(A)
r = call_ingest(renew_body(A, qq_uin=U2, access_token="tok-wrong-uin"))
assert not r["ok"] and r["failed"][0]["id"] == A and token_of(A) == before, r
r = call_ingest(renew_body(A, openid=OID2, access_token="tok-wrong-oid"))
assert not r["ok"] and "指纹" in r["failed"][0]["reason"] and token_of(A) == before, r
r = call_ingest(renew_body(999999))
assert not r["ok"] and r["failed"][0]["id"] == 999999, r
print("T05 拒绝错误 QQ / 错误 openid / 不存在账号 OK")

# 目标角色未出现在本次登录态中：不落盘。
E = make_account(OID1, "999999", U1, age_hours=7, prefix="tok-unknown-role")
r = call_ingest(renew_body(E))
assert not r["ok"] and r["failed"][0]["id"] == E and token_of(E) == "tok-unknown-role", r

# 非 qqmini、未绑定 UIN：拒绝。
C = make_account(OID1, R3, U1, age_hours=7, platform="qc", prefix="tok-qc")
r = call_ingest(renew_body(C))
assert not r["ok"] and "非 qqmini" in r["failed"][0]["reason"] and token_of(C) == "tok-qc", r
D = make_account(OID1, R4, "", age_hours=7, prefix="tok-unmapped")
r = call_ingest(renew_body(D))
assert not r["ok"] and "未绑定" in r["failed"][0]["reason"] and token_of(D) == "tok-unmapped", r
print("T06 角色缺失 / 非 qqmini / 未绑定 UIN 均拒绝写入 OK")

# 停用的健康账号：不进 renew_need，即便被直接请求也跳过。
F = make_account(OID1, R5, U1, age_hours=7, enabled=0, prefix="tok-disabled")
ids = [x["id"] for x in main.api_accounts_renew_need(Req())["accounts"]]
assert F not in ids, ids
r = call_ingest(renew_body(F, access_token="tok-should-not-write"))
assert r["ok"] and not r["renewed"] and r["skipped"][0]["code"] == "disabled", r
assert token_of(F) == "tok-disabled" and db.get_account(F)["enabled"] == 0
# 停用但已失效：仍不进 renew_need（普通/force 都一样），直接请求也只能跳过，
# 不得借续期刷新凭证或清失效标记；以后重新启用后才会回到续期流程。
set_acc(F, invalid=1)
assert F not in [x["id"] for x in main.api_accounts_renew_need(Req())["accounts"]]
assert F not in [x["id"] for x in main.api_accounts_renew_need(Req(), force=True)["accounts"]]
r = call_ingest(renew_body(F, access_token="tok-disabled-repaired", force=True))
assert r["ok"] and not r["renewed"] and r["skipped"][0]["code"] == "disabled", r
fa = db.get_account(F)
assert fa["enabled"] == 0 and fa["login_invalid"] == 1 and token_of(F) == "tok-disabled"
assert F not in [x["id"] for x in main.api_accounts_renew_need(Req())["accounts"]]
# 停用账号即使排在某个启用账号之后、共用同一 QQ/角色，也不能成为续期目标。
assert A in [x["id"] for x in main.api_accounts_renew_need(Req())["accounts"]]
assert F not in [x["id"] for x in main.api_accounts_renew_need(Req())["accounts"]]
r = call_ingest(renew_body(A, renew_account_ids=[A, F], access_token="tok-active-only"))
assert r["ok"] and r["requested"] == [A, F], r
assert [x["id"] for x in r["renewed"]] == [A], r
assert [x["id"] for x in r["skipped"]] == [F] and r["skipped"][0]["code"] == "disabled", r
assert token_of(F) == "tok-disabled" and db.get_account(F)["login_invalid"] == 1
print("T07 停用账号（含失效/force/同 QQ 重复号）不驱动续期且不刷新凭证 OK")

# 只更新本次点名的账号：另一个到期账号不得被顺带改票。
B = make_account(OID1, R2, U1, age_hours=7, prefix="tok-B-old")
set_acc(A, age_hours=7)
b_before = db.get_account(B)
r = call_ingest(renew_body(A, access_token="tok-A-selected"))
assert r["ok"] and r["requested"] == [A] and [x["id"] for x in r["renewed"]] == [A], r
assert token_of(B) == "tok-B-old" and db.get_account(B)["token_issued_at"] == b_before["token_issued_at"]
print("T08 账号级隔离（不误刷同 QQ 的其他账号）OK")

# ================= 123 侧：载荷、在线核对与回执 =================
conf_lines = [
    "PLUGIN_TOKEN=pt", "WEBUI_TOKEN=wt", "INGEST_KEY=test-ingest-key",
    "BACKEND_URL=http://backend.invalid", "PAGE_KEY=pk",
    "RENEW_ATTEMPTS=2", "RENEW_BACKOFF=0", "RENEW_ALERT_COOLDOWN=0",
    "KEEP_QQ_ONLINE=1",
    # 测试用独立 QQ_HOME：凭证/调试文件只写临时目录，不触碰真实部署目录
    "QQ_HOME=" + os.path.join(tmp, "qqhome"),
]
with open(os.environ["HYRZ_QQLOGIN_CONF"], "w", encoding="utf-8") as f:
    f.write("\n".join(conf_lines) + "\n")
sys.path.insert(0, os.path.join(ROOT, "qqlogin"))
import svc

svc.RENEW_ATTEMPTS = 2
svc.RENEW_BACKOFF = 0
svc.RENEW_ALERT_COOLDOWN = 0
svc._alert_state.clear()
ORIG_SWITCH_QQ = svc.switch_qq
ORIG_QUICK_LOGIN = svc.quick_login
ORIG_QUICK_UINS = svc.quick_uins
ORIG_ROLLBACK = svc._rollback_quick_login
ORIG_SET_LAST = svc._set_last
ORIG_SEND_ALERT = svc._send_alert
PLUGIN_CALLS, HTTP_CALLS, STATE = [], [], {"uin": U1}
HTTP_MODE = {"ingest": "all", "need": None}


def fake_logged_in():
    return {"online": bool(STATE["uin"]), "uin": STATE["uin"], "nick": "N", "raw": "{}"}


def fake_plugin(path, data=None, method="POST"):
    PLUGIN_CALLS.append((path, data, method))
    if path == "/status":
        return {"ready": True}
    if path == "/miniapp":
        return {"ok": True, "code": "c0de"}
    return {}


def fake_http(url, data=None, token=None, headers=None, timeout=20):
    HTTP_CALLS.append({"url": url, "data": data, "headers": headers})
    if "qqCodeToSession" in url:
        return {"iRet": 0, "openid": "OID", "ieg_ams_session_token": "T",
                "ieg_ams_token": "A", "ieg_ams_token_time": "123", "ieg_ams_token_v2": "V2"}
    if url.split("?")[0].endswith("/api/accounts/renew_need"):
        return HTTP_MODE["need"]
    if url.endswith("/api/accounts/renew_alert"):
        return {"ok": True, "logged": True}
    if url.endswith("/api/accounts/ingest"):
        ids = list(data.get("renew_account_ids") or [])
        mode = HTTP_MODE["ingest"]
        if mode == "missing":
            return {"ok": True, "qq_uin": data["qq_uin"], "renewed": [{"id": ids[0]}],
                    "skipped": [], "failed": []}
        if mode == "extra":
            return {"ok": True, "qq_uin": data["qq_uin"],
                    "renewed": [{"id": i} for i in ids + [9999]], "skipped": [], "failed": []}
        if mode == "malformed":
            return {"ok": True, "qq_uin": data["qq_uin"], "renewed": []}
        if mode == "failed":
            return {"ok": True, "qq_uin": data["qq_uin"],
                    "renewed": [{"id": i} for i in ids[:-1]], "skipped": [],
                    "failed": [{"id": ids[-1], "reason": "模拟失败"}]}
        if mode == "wrongqq":
            return {"ok": True, "qq_uin": U3,
                    "renewed": [{"id": i} for i in ids], "skipped": [], "failed": []}
        if mode == "okfalse":
            return {"ok": False, "qq_uin": data["qq_uin"], "renewed": [], "skipped": [],
                    "failed": [{"id": i, "reason": "拒绝"} for i in ids]}
        return {"ok": True, "qq_uin": data["qq_uin"],
                "renewed": [{"id": i} for i in ids], "skipped": [], "failed": []}
    return {"ok": True}


svc.qq_logged_in = fake_logged_in
svc.plugin = fake_plugin
svc.http_json = fake_http

# 当前在线 QQ 与目标不一致：必须拒绝，连插件都不能调用。
STATE["uin"] = U2
res = svc.renew_once(U1, [11])
assert not res["ok"] and "不一致" in res["detail"] and not PLUGIN_CALLS and not HTTP_CALLS, res
print("T09 当前在线 QQ 不匹配时拒绝取码 OK")

# 正常路径：载荷带 qq_uin / renew_account_ids / force；回执逐项覆盖才成功。
STATE["uin"] = U1
PLUGIN_CALLS.clear(); HTTP_CALLS.clear(); HTTP_MODE["ingest"] = "all"
res = svc.renew_once(U1, [11, 12, 12])
assert res["ok"] and res["renewed"] == 2 and res["failed"] == 0, res
ingest = [x for x in HTTP_CALLS if x["url"].endswith("/api/accounts/ingest")]
assert len(ingest) == 1 and ingest[0]["headers"] == {"X-Ingest-Key": "test-ingest-key"}
payload = ingest[0]["data"]
assert payload["qq_uin"] == U1 and payload["renew_account_ids"] == [11, 12]
assert payload["renew"] is True and payload["force"] is False
assert payload["openid"] == "OID" and payload["acctype"] == "qqmini"
assert payload["access_token"] == "T" and payload["remark"] == "QQN"
assert "c0de" not in json.dumps(res, ensure_ascii=False)
print("T10 载荷字段 / 去重 / 逐账号回执 OK")

# 手动 force 必须传给后台，避免后台再次以“仍新鲜”跳过。
HTTP_MODE["ingest"] = "all"
res = svc.renew_once(U1, [11], force=True)
assert res["ok"]
payload = [x for x in HTTP_CALLS if x["url"].endswith("/api/accounts/ingest")][-1]["data"]
assert payload["force"] is True
print("T11 force 透传后台 OK")

# 任一异常回执都不能确认成功。
for mode, word in (("missing", "未逐项覆盖"), ("extra", "未逐项覆盖"),
                   ("malformed", "缺少账号级确认"), ("failed", "后台续期失败"),
                   ("wrongqq", "QQ 与目标不一致"), ("okfalse", "后台续期失败")):
    HTTP_MODE["ingest"] = mode
    res = svc.renew_once(U1, [11, 12])
    assert not res["ok"] and word in res["detail"], (mode, res)
    assert res["failed"] >= (1 if mode in ("failed", "okfalse") else 0)
print("T12 缺失/多余/失败/错 QQ/畸形回执全部拒认 OK")

# renew_needed 的正常解析与异常拒收。
HTTP_MODE["need"] = {"ok": True, "accounts": [
    {"id": 31, "qq_uin": U1, "roleId": R1, "login_invalid": 1, "age_hours": 0.2},
    {"id": 31, "qq_uin": U1}, {"id": 32, "qq_uin": "bad"}]}
arr, err = svc.renew_needed(force=True)
assert not err and [x["id"] for x in arr] == [31, 32] and arr[1]["qq_uin"] == "", (arr, err)
assert any("force=1" in x["url"] for x in HTTP_CALLS)
for bad in (None, {"ok": False, "detail": "bad key"}, {"ok": True},
            {"ok": True, "accounts": [{"id": "x"}]}):
    HTTP_MODE["need"] = bad
    arr, err = svc.renew_needed()
    assert err and arr is None, (bad, arr, err)
print("T13 renew_need 解析与拒收 OK")


# ================= 123 侧：按 QQ 分组、独立重试、告警 =================
def reset_cycle():
    svc._alert_state.clear()
    HTTP_CALLS.clear(); PLUGIN_CALLS.clear()
    HTTP_MODE["need"] = None


# 同一 QQ 的账号合并；两个 QQ 依次切换、各自只续自己的账号。
reset_cycle()
need = [
    {"id": 101, "qq_uin": U1}, {"id": 102, "qq_uin": U1},
    {"id": 201, "qq_uin": U2}, {"id": 901, "qq_uin": ""},
]
switch_calls, renew_calls, u2_tries = [], [], [0]
svc.renew_needed = lambda force=False: (need, None)
svc.switch_qq = lambda uin: switch_calls.append(uin) or (True, "ok")


def cycle_renew(uin, ids, force=False):
    renew_calls.append((uin, list(ids), force))
    if uin == U2:
        u2_tries[0] += 1
        if u2_tries[0] == 1:
            return {"ok": False, "detail": "临时失败"}
    return {"ok": True, "detail": "续期成功"}


svc.renew_once = cycle_renew
res = svc.renew_cycle()
assert switch_calls == [U1, U2, U2], switch_calls
assert renew_calls == [(U1, [101, 102], False), (U2, [201], False), (U2, [201], False)], renew_calls
assert not res["ok"] and res["renewed"] == 2 and res["failed"] == 1 and res["failed_targets"] == 1, res
assert "未绑定 QQ UIN" in res["detail"]
alerts = [x for x in HTTP_CALLS if x["url"].endswith("/api/accounts/renew_alert")]
assert len(alerts) == 1 and alerts[0]["data"]["account_ids"] == [901]
assert alerts[0]["headers"] == {"X-Ingest-Key": "test-ingest-key"}
assert "token" not in json.dumps(alerts[0]["data"]).lower()
print("T14 按 QQ 分组串行切换 + 可恢复重试 + 无归属告警 OK")

# 某 QQ 重试耗尽：两次都失败，落一次告警（含该 QQ 和它的账号），不重复切其他组。
reset_cycle()
svc.renew_needed = lambda force=False: ([{"id": 301, "qq_uin": U3}], None)
switch_calls, renew_calls = [], []
svc.switch_qq = lambda uin: switch_calls.append(uin) or (True, "ok")
svc.renew_once = lambda uin, ids, force=False: (
    renew_calls.append((uin, list(ids), force)) or {"ok": False, "detail": "取授权码失败"})
res = svc.renew_cycle()
assert switch_calls == [U3, U3] and len(renew_calls) == 2, (switch_calls, renew_calls)
assert not res["ok"] and res["failed_targets"] == 1 and res["failed"] == 1, res
assert res["attempts"] == 2 and "取授权码失败" in res["detail"], res
alerts = [x for x in HTTP_CALLS if x["url"].endswith("/api/accounts/renew_alert")]
assert len(alerts) == 1 and alerts[0]["data"]["qq_uin"] == U3
assert alerts[0]["data"]["account_ids"] == [301] and alerts[0]["data"]["attempts"] == 2
print("T15 重试耗尽告警与错误详情 OK")

# 切换失败也纳入同组重试，且不会拿错在线 QQ 去续期。
reset_cycle()
svc.renew_needed = lambda force=False: ([{"id": 401, "qq_uin": U1}], None)
switch_n, renew_calls = [0], []
svc.switch_qq = lambda uin: (switch_n.__setitem__(0, switch_n[0] + 1)
                            or ((False, "未进入快速登录") if switch_n[0] == 1 else (True, "ok")))
svc.renew_once = lambda uin, ids, force=False: (
    renew_calls.append((uin, list(ids), force)) or {"ok": True, "detail": "成功"})
res = svc.renew_cycle()
assert switch_n[0] == 2 and renew_calls == [(U1, [401], False)] and res["ok"], (switch_n, renew_calls, res)
print("T16 切换失败先重试，成功后才取码 OK")

# force 完整透传整轮，空列表时也返回完整结构。
reset_cycle()
seen_force, renew_calls = [], []
def force_needed(force=False):
    seen_force.append(force)
    return ([{"id": 501, "qq_uin": U1}] if force else []), None
svc.renew_needed = force_needed
svc.switch_qq = lambda uin: (True, "ok")
svc.renew_once = lambda uin, ids, force=False: (
    renew_calls.append((uin, list(ids), force)) or {"ok": True, "detail": "成功"})
res = svc.renew_cycle(force=False)
assert res["ok"] and res["targets"] == 0 and res["renewed"] == 0 and res["failed"] == 0, res
assert not renew_calls and seen_force == [False]
res = svc.renew_cycle(force=True)
assert res["ok"] and res["renewed"] == 1 and seen_force == [False, True]
assert renew_calls == [(U1, [501], True)]
print("T17 force 整轮透传 + 空轮结构 OK")

# ---------- 快速登录凭证失效：待重新扫码状态、真实错误与回滚 ----------
U4, U5, U6 = "100010004", "100010005", "100010006"
OID_RESCAN, OID_DISABLED = "OPENID_RESCAN_ONE", "OPENID_RESCAN_OFF"
OID_OTHER_QQ, OID_OTHER_PLAT, OID_GENERIC = "OPENID_OTHER_QQ", "OPENID_OTHER_PLAT", "OPENID_GENERIC"


def set_rescan(aid, **kw):
    data = {"renew_rescan_required": 1,
            "renew_rescan_reason": "快速登录凭证已失效，需要重新扫码：登录态已失效，请重新登录",
            "renew_rescan_at": "2026-12-17 06:00:00"}
    data.update(kw)
    db.update_account(aid, data)


def renew_ids(force=True):
    res = main.api_accounts_renew_need(Req(), force=force)
    assert res.get("ok") is True, res
    return [x["id"] for x in res["accounts"]]


a_rescan = make_account(OID_RESCAN, R1, U4, age_hours=12, prefix="tok-rescan-old")
set_rescan(a_rescan)
acc = db.get_account(a_rescan)
assert acc["renew_rescan_required"] == 1 and "登录态已失效" in acc["renew_rescan_reason"]
assert a_rescan not in renew_ids(True)
print("T18 已确认凭证失效的账号不再进入 renew_need（即使 force=1）OK")

# 新建相邻账号：同 QQ 但停用 / 其它 QQ / 其它渠道，全部不能被这次告警误标。
a_disabled = make_account(OID_DISABLED, R2, U4, enabled=0, prefix="tok-dis")
a_other_qq = make_account(OID_OTHER_QQ, R3, U5, prefix="tok-other")
a_other_plat = make_account(OID_OTHER_PLAT, R4, U4, platform="qc", prefix="tok-qc")
alert_res = main.api_accounts_renew_alert(main.RenewAlertBody(
    qq_uin=U4, account_ids=[a_rescan, a_disabled, a_other_qq, a_other_plat],
    detail="WebUI /QQLogin/SetQuickLogin HTTP 500：登录态已失效，请重新登录",
    attempts=1, rescan_required=True), Req())
assert alert_res["marked"] == [a_rescan], alert_res
assert db.get_account(a_rescan)["renew_rescan_required"] == 1
assert not db.get_account(a_disabled)["renew_rescan_required"]
assert not db.get_account(a_other_qq)["renew_rescan_required"]
assert not db.get_account(a_other_plat)["renew_rescan_required"]
assert a_rescan not in renew_ids(True)
dash = main.api_dashboard()
assert [x["id"] for x in dash["rescan_required"]] == [a_rescan], dash["rescan_required"]
assert any(x["id"] == a_rescan and x["renew_rescan_required"] == 1 for x in dash["accounts"])
listed = main.api_accounts(status="rescan_required")
assert [x["id"] for x in listed["accounts"]] == [a_rescan], listed
ok_listed = main.api_accounts(status="ok")
assert a_rescan not in [x["id"] for x in ok_listed["accounts"]]
print("T19 仅标记归属该 QQ 的启用 qqmini 账号；仪表盘/筛选可查，其它账号不受影响 OK")

# 重新扫码入库新登录态后自动清除标记并恢复续期资格。
new_cred = checkin.make_credential(
    OID_RESCAN, "tok-rescan-new", "qqmini", "1112027241",
    role=next(x for x in ROLES if x["roleId"] == R1),
    extra={"ieg_ams_token": "a", "ieg_ams_token_time": "1", "ieg_ams_token_v2": "v"})
db.update_account(a_rescan, {"credential": new_cred})
acc = db.get_account(a_rescan)
assert acc["renew_rescan_required"] == 0 and acc["renew_rescan_reason"] == "" and acc["renew_rescan_at"] == ""
assert a_rescan in renew_ids(True)
assert not any(x["id"] == a_rescan for x in main.api_dashboard()["rescan_required"])
print("T20 新登录态入库自动清除待扫码并恢复续期资格 OK")

a_generic = make_account(OID_GENERIC, R5, U6, prefix="tok-generic")
generic_res = main.api_accounts_renew_alert(main.RenewAlertBody(
    qq_uin=U6, account_ids=[a_generic], detail="SetQuickLogin 后目标 QQ 未上线；回滚：已恢复原在线 QQ",
    attempts=2, rescan_required=False), Req())
assert generic_res["marked"] == [] and not db.get_account(a_generic)["renew_rescan_required"]
assert a_generic in renew_ids(True)
print("T21 普通重试耗尽告警不写待扫码状态，账号仍保留在续期待办 OK")

# T21b 掉线守护重复上报：account_ids 为空时按 QQ 反查已标记账号；已标记过不重复通知/刷日志。
U7 = "100010007"
a_dup = make_account("OPENID_RESCAN_DUP", R2, U7, prefix="tok-rescan-dup")
set_rescan(a_dup)
logs_before = len(db.recent_logs_for_account(a_dup, limit=50))
dup_res = main.api_accounts_renew_alert(main.RenewAlertBody(
    qq_uin=U7, account_ids=[], detail="掉线后快速登录失败：登录态已失效，请重新登录",
    attempts=1, rescan_required=True), Req())
assert dup_res["ok"] is True and dup_res.get("duplicate") is True and dup_res["logged"] is False, dup_res
assert dup_res.get("already_marked") == [a_dup], dup_res
assert len(db.recent_logs_for_account(a_dup, limit=50)) == logs_before
# 同 QQ 新出现未标记的账号时，按 QQ 反查应能把它标记上
a_new_mark = make_account("OPENID_RESCAN_NEW", R3, U7, prefix="tok-rescan-new")
new_res = main.api_accounts_renew_alert(main.RenewAlertBody(
    qq_uin=U7, account_ids=[], detail="掉线后快速登录失败：登录态已失效，请重新登录",
    attempts=1, rescan_required=True), Req())
assert new_res["marked"] == [a_new_mark] and not new_res.get("duplicate"), new_res
assert db.get_account(a_new_mark)["renew_rescan_required"] == 1
assert db.get_account(a_other_qq)["renew_rescan_required"] == 0
print("T21b 掉线守护重报按 QQ 反查补齐账号；已标记账号不重复通知/刷日志 OK")

INVALID_MSG = "快速登录 SetQuickLogin 请求失败：WebUI /QQLogin/SetQuickLogin HTTP 500：登录态已失效，请重新登录"
for msg, expected in [
    (INVALID_MSG, True),
    ("目标 QQ 123 不在快速登录列表", True),
    (INVALID_MSG + "；回滚：已恢复原在线 QQ 10001", True),
    ("快速登录 SetQuickLogin 请求失败：WebUI /QQLogin/SetQuickLogin HTTP 500：Internal Server Error", False),
    ("快速登录 SetQuickLogin 请求失败：URLError: timed out", False),
    ("SetQuickLogin 后目标 QQ 123 未上线；回滚：已恢复原在线 QQ 10001", False),
    ("SetQuickLogin 后目标 QQ 123 未上线；回滚：回滚原在线 QQ 10001 失败：登录态已失效，请重新登录", False),
    ("读取快速登录列表失败：WebUI /QQLogin/GetQuickLoginList HTTP 500：登录态已失效，请重新登录", False),
]:
    assert svc._quick_credential_invalid(msg) is expected, msg
print("T22 明确凭证失效才分类为需扫码；临时 HTTP/未上线/回滚错误/列表读取失败均不误判 OK")

# 真实错误透传 + 明确失效首轮即停、其它 QQ 照常重试，告警标记分别传递。
alerts, sw_calls, renew_calls = [], {}, []
def sw_rescan_case(uin):
    sw_calls[uin] = sw_calls.get(uin, 0) + 1
    if uin == U4:
        return False, INVALID_MSG + "；回滚：已恢复原在线 QQ " + U1
    return False, "SetQuickLogin 后目标 QQ %s 未上线；回滚：已恢复原在线 QQ %s" % (uin, U1)
def capture_alert(uin, ids, detail, attempts, rescan_required=False):
    alerts.append((uin, list(ids), detail, attempts, bool(rescan_required)))
    return True
def no_renew(*a, **k):
    renew_calls.append((a, k))
    return {"ok": True, "detail": "不应调用"}
svc.renew_needed = lambda force=False: ([{"id": 801, "qq_uin": U4}, {"id": 802, "qq_uin": U5}], None)
svc.switch_qq = sw_rescan_case
svc.renew_once = no_renew
svc._send_alert = capture_alert
svc._alert_state.clear()
res = svc.renew_cycle()
assert sw_calls == {U4: 1, U5: 2}, sw_calls
assert not renew_calls and not res["ok"] and res["failed_targets"] == 2
assert res["rescan_targets"] == [U4] and res["success_targets"] == 0
assert "登录态已失效" in res["detail"]
assert [(x[0], x[1], x[3], x[4]) for x in alerts] == [
    (U4, [801], 1, True), (U5, [802], 2, False)], alerts
assert "登录态已失效" in alerts[0][2] and "未上线" in alerts[1][2]
print("T23 凭证失效首轮停且标记 rescan；临时失败仍重试；真实错误与告警标志完整透传 OK")

# 底层切换：已注销原 QQ 后失败必须静默恢复原在线 QQ；回滚失败不能伪装成功。
def run_switch_scenario(target, initial_uin, login_fn, logout_fn=None):
    # T24 只验证回滚语义：关闭「重启后重试一次」（该重试由 T26 单独覆盖）
    state = {"uin": initial_uin}
    calls = []
    saved = (svc.qq_logged_in, svc.qq_logout, svc.quick_login,
             svc.wait_webui_ready, svc.plugin, svc.time.sleep, svc.restart_qq,
             svc.ROTATE_RELOGIN_RETRY)
    svc.ROTATE_RELOGIN_RETRY = 0
    def logged():
        return {"online": bool(state["uin"]), "uin": state["uin"], "nick": "N", "raw": "{}"}
    def logout():
        calls.append("logout")
        if logout_fn:
            return logout_fn(state)
        state["uin"] = ""
        return "ok:{}"
    def login(u):
        calls.append("login:" + u)
        return login_fn(state, u)
    def ready(path, data=None, method="POST"):
        calls.append("plugin:" + path)
        return {"ready": True}
    def restart(reason):
        calls.append("restart")
        return True
    svc.qq_logged_in, svc.qq_logout, svc.quick_login = logged, logout, login
    svc.wait_webui_ready = lambda timeout=90: True
    svc.plugin = ready
    svc.time.sleep = lambda sec: None
    svc.restart_qq = restart
    try:
        return ORIG_SWITCH_QQ(target), state, calls
    finally:
        (svc.qq_logged_in, svc.qq_logout, svc.quick_login,
         svc.wait_webui_ready, svc.plugin, svc.time.sleep, svc.restart_qq,
         svc.ROTATE_RELOGIN_RETRY) = saved


def login_target_fails(state, u):
    if u == U1:
        state["uin"] = U1
        return True, "原 QQ 已上线"
    return False, INVALID_MSG


sw_res, st, calls = run_switch_scenario(U3, U1, login_target_fails)
assert not sw_res[0] and "登录态已失效" in sw_res[1] and "已恢复原在线 QQ " + U1 in sw_res[1], sw_res
assert st["uin"] == U1 and calls == ["logout", "login:" + U3, "login:" + U1, "plugin:/status"], (st, calls)
assert svc._quick_credential_invalid(sw_res[1]) is True

def login_transient(state, u):
    if u == U1:
        state["uin"] = U1
        return True, "原 QQ 已上线"
    return False, "SetQuickLogin 后目标 QQ %s 未上线" % u


sw_res, st, calls = run_switch_scenario(U3, U1, login_transient)
assert not sw_res[0] and "未上线" in sw_res[1] and "已恢复原在线 QQ " + U1 in sw_res[1], sw_res
assert st["uin"] == U1 and svc._quick_credential_invalid(sw_res[1]) is False


def login_both_fail(state, u):
    return False, INVALID_MSG


sw_res, st, calls = run_switch_scenario(U3, U1, login_both_fail)
assert not sw_res[0] and "已恢复原在线 QQ" not in sw_res[1]
assert "回滚原在线 QQ %s 失败" % U1 in sw_res[1] and "登录态已失效" in sw_res[1]
assert st["uin"] == "" and svc._quick_credential_invalid(sw_res[1]) is True


def logout_ineffective(state):
    return "fail:{\"message\":\"logout rejected\"}"


sw_res, st, calls = run_switch_scenario(U3, U1, login_transient, logout_ineffective)
assert not sw_res[0] and "仍在线 QQ " + U1 in sw_res[1], sw_res
assert st["uin"] == U1 and calls == ["logout"], (st, calls)
print("T24 切换失败回滚上线成功/失败/原 QQ 未下线均如实反映，瞬时错误不误标待扫码 OK")

# 列表读取失败（哪怕底层文本含登录态字样）仍是临时读取故障，不能当快速登录凭证失效。
old_webui = svc.webui
def webui_list_boom(*a, **k):
    raise RuntimeError("WebUI /QQLogin/GetQuickLoginList HTTP 500：登录态已失效，请重新登录")
svc.webui = webui_list_boom
try:
    strict_raised = False
    try:
        ORIG_QUICK_UINS(strict=True)
    except RuntimeError:
        strict_raised = True
    ok, msg = ORIG_QUICK_LOGIN(U1)
finally:
    svc.webui = old_webui
assert strict_raised and not ok and msg.startswith("读取快速登录列表失败："), (strict_raised, ok, msg)
assert svc._quick_credential_invalid(msg) is False
print("T25 快速登录列表读取失败不误注销/不误要求扫码，真实底层错误保留在状态中 OK")

# ---------- 快速登录失败先重启 NapCat 重试一次；掉线守护（常驻在线模式） ----------
# T26：switch_qq 首次快速登录报凭证失效 -> 重启一次后快速登录成功（不误报需扫码）
def login_fail_then_ok(state, u):
    if calls_restart[0] == 0:
        return False, INVALID_MSG
    state["uin"] = u
    return True, "目标 QQ 已上线"


calls_restart = [0]
_orig_restart = svc.restart_qq
def _counting_restart(reason):
    calls_restart[0] += 1
    return True
# run_switch_scenario 会替换 restart_qq；这里手工搭场景
def _t26():
    assert svc.ROTATE_RELOGIN_RETRY == 1
    state = {"uin": ""}
    calls = []
    saved = (svc.qq_logged_in, svc.qq_logout, svc.quick_login,
             svc.wait_webui_ready, svc.plugin, svc.time.sleep, svc.restart_qq)
    svc.qq_logged_in = lambda: {"online": bool(state["uin"]), "uin": state["uin"], "nick": "N", "raw": "{}"}
    svc.qq_logout = lambda: "ok:{}"
    def login(u):
        calls.append("login:" + u)
        if calls_restart[0] == 0:
            return False, INVALID_MSG
        state["uin"] = u
        return True, "目标 QQ 已上线"
    svc.quick_login = login
    svc.wait_webui_ready = lambda timeout=90: True
    svc.plugin = lambda path, data=None, method="POST": {"ready": True}
    svc.time.sleep = lambda sec: None
    def restart(reason):
        calls_restart[0] += 1
        calls.append("restart")
        return True
    svc.restart_qq = restart
    try:
        return ORIG_SWITCH_QQ(U3), state, calls
    finally:
        (svc.qq_logged_in, svc.qq_logout, svc.quick_login,
         svc.wait_webui_ready, svc.plugin, svc.time.sleep, svc.restart_qq) = saved


res26, st26, calls26 = _t26()
assert res26[0] and st26["uin"] == U3 and calls26 == ["login:" + U3, "restart", "login:" + U3], (res26, st26, calls26)
# 重启后仍失败：保留第一次的凭证失效错误，上层仍能判定需扫码
calls_restart[0] = 0
saved26 = (svc.qq_logged_in, svc.qq_logout, svc.quick_login, svc.wait_webui_ready, svc.plugin, svc.time.sleep, svc.restart_qq)
svc.qq_logged_in = lambda: {"online": False, "uin": "", "nick": "", "raw": "{}"}
svc.qq_logout = lambda: "ok:{}"
svc.quick_login = lambda u: (False, INVALID_MSG)
svc.wait_webui_ready = lambda timeout=90: True
svc.plugin = lambda path, data=None, method="POST": {"ready": True}
svc.time.sleep = lambda sec: None
def _restart26b(reason):
    calls_restart[0] += 1
    return True
svc.restart_qq = _restart26b
try:
    r_bad, m_bad = ORIG_SWITCH_QQ(U3)
finally:
    (svc.qq_logged_in, svc.qq_logout, svc.quick_login, svc.wait_webui_ready, svc.plugin, svc.time.sleep, svc.restart_qq) = saved26
assert not r_bad and calls_restart[0] == 1 and svc._quick_credential_invalid(m_bad) and "登录态已失效" in m_bad, (r_bad, m_bad, calls_restart)
print("T26 快速登录报凭证失效先重启 NapCat 重试一次；仍失败保留原始错误供判定需扫码 OK")

# T27：常驻在线模式掉线守护 keepalive_once
saved27 = (svc.qq_logged_in, svc.quick_login, svc.plugin, svc.time.sleep, svc.restart_qq, svc.RENEW_UINS)
try:
    svc.RENEW_UINS = {U1}
    svc.plugin = lambda path, data=None, method="POST": {"ready": True}
    svc.time.sleep = lambda sec: None
    # 在线且是目标 -> 什么都不做
    svc.qq_logged_in = lambda: {"online": True, "uin": U1, "nick": "N", "raw": "{}"}
    svc.quick_login = lambda u: (_ for _ in ()).throw(AssertionError("不应快速登录"))
    ka = svc.keepalive_once()
    assert ka["ok"] and not ka["rescan_required"], ka
    # 在线的是别的 QQ -> 不抢登
    svc.qq_logged_in = lambda: {"online": True, "uin": U2, "nick": "N", "raw": "{}"}
    ka = svc.keepalive_once()
    assert ka["ok"] and not ka["rescan_required"] and "不是本实例目标" in ka["detail"], ka
    # 掉线 -> 快速登录一次成功 -> 恢复在线
    state27 = {"uin": ""}
    svc.qq_logged_in = lambda: {"online": bool(state27["uin"]), "uin": state27["uin"], "nick": "N", "raw": "{}"}
    def login27(u):
        state27["uin"] = u
        return True, "目标 QQ 已上线"
    svc.quick_login = login27
    ka = svc.keepalive_once()
    assert ka["ok"] and not ka["rescan_required"] and state27["uin"] == U1, ka
    # 掉线 -> 快速登录报凭证失效 -> 重启后重试成功 -> 不标需扫码
    state27["uin"] = ""
    n27 = [0]
    def login27b(u):
        n27[0] += 1
        if n27[0] == 1:
            return False, INVALID_MSG
        state27["uin"] = u
        return True, "目标 QQ 已上线"
    svc.quick_login = login27b
    svc.restart_qq = lambda reason: True
    ka = svc.keepalive_once()
    assert ka["ok"] and not ka["rescan_required"] and n27[0] == 2 and state27["uin"] == U1, ka
    # 掉线 -> 重启后仍报凭证失效 -> rescan_required=True（交给 renew_cycle 原有告警/标记流程）
    state27["uin"] = ""
    svc.quick_login = lambda u: (False, INVALID_MSG)
    ka = svc.keepalive_once()
    assert not ka["ok"] and ka["rescan_required"] and "登录态已失效" in ka["detail"], ka
    # 临时错误（未上线/超时）不算凭证失效
    svc.quick_login = lambda u: (False, "SetQuickLogin 后目标 QQ %s 未上线" % u)
    ka = svc.keepalive_once()
    assert not ka["ok"] and not ka["rescan_required"], ka
    # 未配置唯一 RENEW_UINS -> 跳过
    svc.RENEW_UINS = set()
    ka = svc.keepalive_once()
    assert ka["ok"] and not ka["rescan_required"], ka
    # 已通知需扫码（_rescan_notified）后不再每轮重启/重试，直到重新在线/入库成功才恢复
    svc.RENEW_UINS = {U1}
    svc._rescan_notified.clear()
    svc.qq_logged_in = lambda: {"online": False, "uin": "", "nick": "", "raw": "{}"}
    n27b = [0]
    def login27c(u):
        n27b[0] += 1
        return False, INVALID_MSG
    svc.quick_login = login27c
    svc.restart_qq = lambda reason: True
    ka = svc.keepalive_once()
    assert not ka["ok"] and ka["rescan_required"] and n27b[0] == 2, (ka, n27b)
    svc._rescan_notified.add(U1)
    ka = svc.keepalive_once()
    assert ka["ok"] and not ka["rescan_required"] and n27b[0] == 2, (ka, n27b)
    # 重新在线后自动解除「已通知」状态
    svc.qq_logged_in = lambda: {"online": True, "uin": U1, "nick": "N", "raw": "{}"}
    ka = svc.keepalive_once()
    assert ka["ok"] and U1 not in svc._rescan_notified, ka
    # 有扫码会话进行中时跳过掉线检查（不抢登、不重启打断扫码）
    class _S: pass
    _s = _S(); _s.state = "waiting"; _s.created = svc.time.time()
    with svc.SESS_LOCK:
        svc.SESSIONS["t27sid"] = _s
    try:
        svc.qq_logged_in = lambda: {"online": False, "uin": "", "nick": "", "raw": "{}"}
        ka = svc.keepalive_once()
        assert ka["ok"] and "扫码会话" in ka["detail"], ka
    finally:
        with svc.SESS_LOCK:
            svc.SESSIONS.pop("t27sid", None)
        svc._rescan_notified.clear()
finally:
    (svc.qq_logged_in, svc.quick_login, svc.plugin, svc.time.sleep, svc.restart_qq, svc.RENEW_UINS) = saved27
    svc._rescan_notified.clear()
print("T27 常驻在线掉线守护：在线不动/他号不抢/掉线快速登录恢复/失效先重启重试/仍失效才需扫码/临时错误不误判 OK")

# T28：重启后快速登录列表短暂为空是启动竞态，轮询等到目标出现后应继续上线，不能误报需扫码。
saved28 = (svc.quick_uins, svc.webui, svc.qq_logged_in, svc.time.sleep, svc.QUICK_LIST_WAIT)
try:
    seq28 = [[], [], [U1]]
    calls28 = []
    def quick_uins28(strict=False):
        calls28.append(strict)
        return seq28.pop(0) if seq28 else [U1]
    svc.quick_uins = quick_uins28
    svc.time.sleep = lambda sec: None
    svc.webui = lambda action, params=None: {}
    svc.qq_logged_in = lambda: {"online": True, "uin": U1, "nick": "N", "raw": "{}"}
    ok28, msg28 = ORIG_QUICK_LOGIN(U1)
    assert ok28 and msg28 == "目标 QQ 已上线" and len(calls28) == 3, (ok28, msg28, calls28)
    # 超过宽限期仍无目标：如实报不在列表（由上层按凭证失效处理）。
    svc.QUICK_LIST_WAIT = 0
    svc.quick_uins = lambda strict=False: []
    ok28, msg28 = ORIG_QUICK_LOGIN(U1)
    assert not ok28 and "不在快速登录列表" in msg28, (ok28, msg28)
finally:
    (svc.quick_uins, svc.webui, svc.qq_logged_in, svc.time.sleep, svc.QUICK_LIST_WAIT) = saved28
print("T28 快速登录列表启动竞态：轮询等到目标后正常上线；超时仍缺失才报不在列表 OK")

print("ALL_RENEW_TESTS_PASSED")
