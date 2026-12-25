# -*- coding: utf-8 -*-
"""离线回归：改密撤销其他会话；转发头仅由可信代理提供。"""
import os
import sys
import tempfile
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
tmp = tempfile.TemporaryDirectory(prefix="hyrz-auth-test-")
os.environ["HYRZ_DB"] = os.path.join(tmp.name, "auth.db")
os.environ.pop("ADMIN_PASSWORD", None)
os.environ.pop("HYRZ_TRUSTED_PROXIES", None)
import db
import auth
import main

db.init_db()
pw = auth.ensure_admin_password()
a = auth.login(pw)
b = auth.login(pw)
assert a != b and auth.valid_session(a) and auth.valid_session(b)
ok, msg = main.api_change_password(
    main.ChangePwdBody(old_password=pw, new_password="new-password"),
    SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={}), token=a)
assert ok and auth.valid_session(a) and not auth.valid_session(b)
assert auth.login(pw) is None and auth.login("new-password")
assert auth.change_password("wrong", "another-password", keep_token=a)[0] is False
assert auth.valid_session(a)

def ip(peer, xff=""):
    headers = {"x-forwarded-for": xff} if xff else {}
    return main._client_ip(SimpleNamespace(client=SimpleNamespace(host=peer), headers=headers))

assert ip("203.0.113.9", "1.2.3.4") == "203.0.113.9", "untrusted peer must not spoof XFF"
assert ip("127.0.0.1", "1.2.3.4, 198.51.100.20") == "198.51.100.20"
assert ip("127.0.0.1", "1.2.3.4, 127.0.0.1") == "1.2.3.4"
assert ip("127.0.0.1", "1.2.3.4, garbage") == "127.0.0.1"
assert ip("127.0.0.1") == "127.0.0.1"
os.environ["HYRZ_TRUSTED_PROXIES"] = "10.0.0.0/8"
assert ip("127.0.0.1", "1.2.3.4") == "127.0.0.1"
assert ip("10.1.2.3", "1.2.3.4") == "1.2.3.4"
print("PASS: password rotation revokes other sessions + trusted-proxy client IP")
