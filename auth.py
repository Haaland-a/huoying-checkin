# -*- coding: utf-8 -*-
"""
后台登录鉴权：PBKDF2-SHA256 密码哈希 + 服务端会话 token。
- 密码来源：首次启动用环境变量 ADMIN_PASSWORD 初始化 settings 表；之后只认表内哈希，
  这样在后台修改密码才会立即生效。没有环境变量时首次自动生成随机密码并返回。
- 会话：内存 token，12 小时有效期，每次请求滑动续期。
"""
import os
import hmac
import hashlib
import secrets
import time

import db

SESSION_TTL = 12 * 3600
_sessions = {}          # token -> expire_ts
_lock = None

try:
    import threading
    _lock = threading.Lock()
except Exception:
    _lock = None


def hash_password(pw, salt=None):
    if salt is None:
        salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, 200_000)
    return salt.hex() + ":" + dk.hex()


def verify_password(pw, stored):
    try:
        salt_hex, dk_hex = stored.split(":", 1)
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"),
                                 bytes.fromhex(salt_hex), 200_000)
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


def _env_password():
    return os.environ.get("ADMIN_PASSWORD")


def ensure_admin_password():
    """启动时确保存在管理员密码；返回首次随机生成的明文密码（仅此一次）。"""
    stored = db.get_setting("admin_password_hash")
    if stored:
        return None
    env_pw = _env_password()
    if env_pw:
        # 环境变量只负责初始化；落库为哈希后，后台改密不受旧环境变量覆盖。
        db.set_setting("admin_password_hash", hash_password(env_pw))
        return None
    # 首次：生成随机密码
    pw = secrets.token_urlsafe(9)
    db.set_setting("admin_password_hash", hash_password(pw))
    return pw


def login(password):
    """验证密码；成功返回 session token，失败返回 None。"""
    stored = db.get_setting("admin_password_hash")
    if stored:
        ok = verify_password(password, stored)
    else:
        # 兼容尚未执行启动钩子的调用方 / 旧库。
        env_pw = _env_password()
        ok = bool(env_pw) and hmac.compare_digest(password, env_pw)
    if not ok:
        return None
    token = secrets.token_urlsafe(32)
    if _lock:
        with _lock:
            _sessions[token] = time.time() + SESSION_TTL
    else:
        _sessions[token] = time.time() + SESSION_TTL
    return token


def change_password(old_password, new_password, keep_token=None):
    if not new_password or len(new_password) < 6:
        return False, "新密码至少 6 位"
    stored = db.get_setting("admin_password_hash")
    if stored:
        old_ok = verify_password(old_password, stored)
    else:
        env_pw = _env_password()
        old_ok = bool(env_pw) and hmac.compare_digest(old_password, env_pw)
    if not old_ok:
        return False, "原密码错误"
    with _lock:
        db.set_setting("admin_password_hash", hash_password(new_password))
        # 密码轮换与撤销会话在同一临界区完成，避免旧会话在改密后继续续期。
        for token in list(_sessions):
            if token != keep_token:
                _sessions.pop(token, None)
    return True, "密码已更新"


def valid_session(token):
    if not token:
        return False
    exp = _sessions.get(token)
    if exp and exp > time.time():
        # 滑动续期
        if _lock:
            with _lock:
                _sessions[token] = time.time() + SESSION_TTL
        else:
            _sessions[token] = time.time() + SESSION_TTL
        return True
    _sessions.pop(token, None)
    return False


def revoke_session(token):
    _sessions.pop(token, None)
