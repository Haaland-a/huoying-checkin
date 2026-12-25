# -*- coding: utf-8 -*-
"""离线回归：轮换池的账号归属过滤与每组结束后释放登录位。

运行：python tools/test_rotation_logic.py
不联网；续期/切换/告警均为内存桩。
"""
import importlib.util
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SVC = os.path.join(ROOT, "qqlogin", "svc.py")
TMP = tempfile.mkdtemp(prefix="rotlogic_")
COUNTER = [0]


def load(extra):
    COUNTER[0] += 1
    conf = os.path.join(TMP, "qqlogin_%d.env" % COUNTER[0])
    base = {
        "BACKEND_URL": "http://127.0.0.1:9",
        "INGEST_KEY": "test-key",
        "KEEP_QQ_ONLINE": "1",
        "ROTATE_MODE": "1",
        "RENEW_ENABLED": "1",
        "RENEW_ATTEMPTS": "1",
        "RENEW_BACKOFF": "0",
        "RENEW_INTERVAL": "60",
        "PORT": "0",
    }
    base.update(extra)
    with open(conf, "w", encoding="utf-8") as f:
        for k, v in base.items():
            f.write("%s=%s\n" % (k, v))
    os.environ["HYRZ_QQLOGIN_CONF"] = conf
    spec = importlib.util.spec_from_file_location("svc_rot_%d" % COUNTER[0], SVC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def wire(mod, accounts, fail=False):
    calls = []
    logouts = []

    def fake_switch(uin):
        calls.append(("switch", uin))
        return True, "ok"

    def fake_renew(uin, ids, force=False):
        calls.append(("renew", uin, list(ids), bool(force)))
        if fail:
            return mod._set_last(uin, False, "boom", failed=len(ids))
        return mod._set_last(uin, True, "ok", renewed=len(ids))

    def fake_logout(reason=""):
        logouts.append(reason)
        return "ok"

    mod.renew_needed = lambda force=False: (list(accounts), None)
    mod.switch_qq = fake_switch
    mod.renew_once = fake_renew
    mod._send_alert = lambda *a, **k: True
    mod.rotate_logout = fake_logout
    return calls, logouts


A = {"id": 1, "qq_uin": "11111111111"}
B = {"id": 2, "qq_uin": "22222222222"}

# T01 主实例（无 RENEW_UINS，仅排除第二个实例负责的 QQ）：只处理自己的号，并释放登录位。
m = load({"RENEW_UINS": "", "RENEW_EXCLUDE_UINS": "22222222222"})
assert m.ROTATE_MODE and not m.SESSION_KEEP_ONLINE
calls, logouts = wire(m, [A, B])
res = m.renew_cycle(False)
assert res["ok"] and res["targets"] == 1 and res["accounts"] == 1, res
assert [c for c in calls if c[0] == "switch"] == [("switch", "11111111111")], calls
assert [c for c in calls if c[0] == "renew"] == [("renew", "11111111111", [1], False)], calls
assert logouts and logouts[0] == "group 11111111111 done" and logouts[-1] == "cycle end", logouts
print("T01 主实例排除他池 QQ 并在组后注销 OK")

# T02 第二实例（RENEW_UINS 限定自己的 QQ）：只处理自己的号。
m = load({"RENEW_UINS": "22222222222", "RENEW_EXCLUDE_UINS": ""})
calls, logouts = wire(m, [A, B])
res = m.renew_cycle(False)
assert res["ok"] and res["targets"] == 1 and res["accounts"] == 1, res
assert [c for c in calls if c[0] == "switch"] == [("switch", "22222222222")], calls
assert logouts and logouts[0] == "group 22222222222 done", logouts
print("T02 第二实例只处理 RENEW_UINS OK")

# T03 没有到期账号：不切号、不取码，只确保空闲（不占登录位）。
m = load({"RENEW_UINS": "", "RENEW_EXCLUDE_UINS": "22222222222"})
calls, logouts = wire(m, [B])
res = m.renew_cycle(False)
assert res["ok"] and res["targets"] == 0, res
assert calls == [], calls
assert logouts == ["no due accounts"], logouts
print("T03 无到期账号保持空闲 OK")

# T04 续期失败也要释放登录位，避免坏号长期占着唯一登录位。
m = load({"RENEW_UINS": "", "RENEW_EXCLUDE_UINS": "22222222222"})
calls, logouts = wire(m, [A], fail=True)
res = m.renew_cycle(False)
assert not res["ok"] and res["failed_targets"] == 1, res
assert logouts and logouts[0] == "group 11111111111 done" and logouts[-1] == "cycle end", logouts
print("T04 续期失败仍释放登录位 OK")

# T05 rotate_logout 本体：在线则注销并确认下线；已空闲则不重复注销。
m = load({"ROTATE_MODE": "1"})
state = {"online": True, "logouts": 0}


def fake_status():
    return {"online": state["online"], "uin": "11111111111" if state["online"] else ""}


def fake_logout():
    state["logouts"] += 1
    state["online"] = False
    return "ok:test"


m.qq_logged_in = fake_status
m.qq_logout = fake_logout
assert m.rotate_logout("unit") == "ok"
assert state["logouts"] == 1
assert m.rotate_logout("again") == "already_idle"
assert state["logouts"] == 1
print("T05 rotate_logout 在线注销/空闲不重复 OK")

# T06 默认关闭：ROTATE_MODE 未配置时保持原行为，不触发轮换注销。
m = load({"ROTATE_MODE": "0"})
assert not m.ROTATE_MODE and m.SESSION_KEEP_ONLINE
print("T06 默认兼容原模式 OK")
print("ALL ROTATION LOGIC TESTS PASSED")
