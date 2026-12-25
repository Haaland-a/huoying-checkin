# -*- coding: utf-8 -*-
"""代理认证信息不回显；留空编辑保留原认证，显式清空才删除。仅使用临时数据库。"""
import os
import sys
import tempfile
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from cryptography.fernet import Fernet

_tmp = tempfile.TemporaryDirectory(prefix="hyrz-proxy-redact-")
os.environ["FERNET_KEY"] = Fernet.generate_key().decode()
os.environ["HYRZ_DB"] = os.path.join(_tmp.name, "test.db")

import db
import proxy_pool
import main

db.init_db()

req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={})


def update(pid, **extra):
    fields = dict(name="primary", scheme="http", host="127.0.0.2", port=18081,
                  enabled=1, max_concurrency=2)
    fields.update(extra)
    body = main.ProxyBody(**fields)
    main.api_proxy_update(pid, body, req, None)


def stored(pid):
    return proxy_pool.get_proxy(pid, with_secret=True)


pid = main.api_proxy_create(main.ProxyBody(
    name="primary", scheme="http", host="127.0.0.2", port=18081,
    username="secret-account", password="secret-password"), req, None)["id"]
pub = proxy_pool.get_proxy(pid)
assert "username" not in pub and "password" not in pub and "password_enc" not in pub, pub
assert pub["has_username"] is True and pub["has_password"] is True and pub["proxy_url"] == "", pub
assert "secret" not in str(pub) and "secret" not in str(proxy_pool.list_proxies()), pub
assert stored(pid)["username"] == "secret-account" and stored(pid)["password"] == "secret-password"

# 与前端「编辑不输入用户名、密码」相同：省略两个字段，原认证保持不变。
update(pid, enabled=1, max_concurrency=2, name="renamed")
assert stored(pid)["username"] == "secret-account" and stored(pid)["password"] == "secret-password"
assert stored(pid)["name"] == "renamed" and stored(pid)["status"] == "unknown"

# 输入新用户名但密码留空：替换用户名，沿用原密码。
update(pid, enabled=1, max_concurrency=2, name="renamed", username="new-account")
assert stored(pid)["username"] == "new-account" and stored(pid)["password"] == "secret-password"

# 显式清空认证：用户名、密码都真的删除，而不是留空界面仍保留旧密文。
update(pid, enabled=1, max_concurrency=2, name="renamed", username="", clear_username=True)
assert stored(pid)["username"] == "" and stored(pid)["password"] == ""
pub = proxy_pool.get_proxy(pid)
assert pub["has_username"] is False and pub["has_password"] is False and "username" not in pub, pub
print("PASS: proxy public redaction + edit/clear semantics")
