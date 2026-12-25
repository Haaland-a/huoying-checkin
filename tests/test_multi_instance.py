# -*- coding: utf-8 -*-
"""离线回归：多 NapCat 实例配置与 RENEW_UINS 归属过滤（不联网，不触碰真实 QQ）。"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
tmp = tempfile.mkdtemp(prefix="multiqq_")
conf = os.path.join(tmp, "qqlogin.env")
with open(conf, "w", encoding="utf-8") as f:
    f.write("\n".join([
        "WEBUI_TOKEN=unit-test-token",
        "PLUGIN_TOKEN=unit-test-plugin",
        "BACKEND_URL=http://127.0.0.1:1",
        "INGEST_KEY=unit-test-ingest",
        "PAGE_KEY=0123456789abcdef",
        "PAGE_BASE=https://example.invalid/qqlogin18/",
        "PORT=18082",
        "QQ_HOME=" + tmp,
        "WEBUI_PORT=6199",
        "QQ_CONTAINER=hyrz-qq18",
        "RENEW_UINS=100010001",
    ]))
os.environ["HYRZ_QQLOGIN_CONF"] = conf
sys.path.insert(0, os.path.join(ROOT, "qqlogin"))
import svc  # noqa: E402

assert svc.QQ_HOME == tmp
assert svc.WEBUI == "http://127.0.0.1:6199/api"
assert svc.PLUGIN == "http://127.0.0.1:6199/plugin/qq-miniapp-openauth/api"
assert svc.QQ_CONTAINER == "hyrz-qq18"
assert svc.CRED_FILE == os.path.join(tmp, ".webui_cred")
assert svc.DEBUG_CRED_FILE == os.path.join(tmp, ".last_cred.json")
assert svc.RENEW_UINS == {"100010001"}

calls = []
svc.renew_needed = lambda force=False: ([
    {"id": 17, "qq_uin": "100020002"},
    {"id": 18, "qq_uin": "100010001"},
    {"id": 19, "qq_uin": ""},
], None)
svc.switch_qq = lambda uin: (calls.append(("switch", uin)) or (True, "目标 QQ 已在线"))
svc.renew_once = lambda uin, ids, force=False: (
    calls.append(("renew", uin, tuple(ids))) or svc._set_last(uin, True, "ok", renewed=len(ids))
)
res = svc.renew_cycle()
assert res["ok"] is True and res["targets"] == 1 and res["success_targets"] == 1, res
assert calls == [("switch", "100010001"), ("renew", "100010001", (18,))], calls

# 没有本实例负责的到期账号时：不切换、不续期、不告警。
calls.clear()
svc.renew_needed = lambda force=False: ([{"id": 17, "qq_uin": "100020002"}], None)
res = svc.renew_cycle()
assert res["ok"] is True and res["targets"] == 0 and not calls, (res, calls)

print("ALL_MULTI_INSTANCE_TESTS_PASSED")
