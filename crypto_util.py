# -*- coding: utf-8 -*-
"""
凭证加密工具：Fernet (AES-128-CBC + HMAC-SHA256)。
密钥来源优先级：
  1. 环境变量 FERNET_KEY（服务器部署用，密钥与凭证文件/数据库分开存放）
  2. 本地 key_path 文件（开发环境，如 config/fernet_key）
所有函数不打印、不记录密钥与明文。
"""
import os
import json
from cryptography.fernet import Fernet


def get_key(key_path=None):
    """优先读环境变量 FERNET_KEY，否则读本地密钥文件；不存在则生成。"""
    env_key = os.environ.get("FERNET_KEY")
    if env_key:
        return env_key.strip().encode("utf-8")
    if key_path:
        key_path = os.path.abspath(key_path)
        if os.path.exists(key_path):
            with open(key_path, "rb") as f:
                return f.read().strip()
        key = Fernet.generate_key()
        os.makedirs(os.path.dirname(key_path), exist_ok=True)
        with open(key_path, "wb") as f:
            f.write(key)
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
        return key
    raise RuntimeError("缺少 FERNET_KEY 环境变量或本地密钥文件 key_path")


def fernet(key_path=None):
    return Fernet(get_key(key_path))


def encrypt_str(plaintext, key_path=None):
    """加密字符串，返回 base64 文本（可存数据库）。"""
    return fernet(key_path).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_str(token, key_path=None):
    """解密 base64 文本为原字符串。"""
    return fernet(key_path).decrypt(token.encode("ascii")).decode("utf-8")


def encrypt_json(data, key_path=None, out_path=None):
    """加密 dict；out_path 给定则写入文件（二进制，兼容 decrypt_json）。"""
    token = encrypt_str(json.dumps(data, ensure_ascii=False), key_path)
    if out_path:
        with open(out_path, "wb") as fp:
            fp.write(token.encode("ascii"))
    return token


def decrypt_json(key_path, enc_path):
    """从密文文件读取 dict（兼容旧 credentials.enc）。"""
    with open(enc_path, "rb") as fp:
        token = fp.read().strip().decode("ascii")
    return json.loads(decrypt_str(token, key_path))


def load_or_create_key(key_path):
    """兼容旧接口别名。"""
    return get_key(key_path)


def mask(value, keep=4):
    """日志脱敏：只保留首尾 keep 位，中间打星。"""
    if value is None:
        return None
    s = str(value)
    if len(s) <= keep * 2:
        return "*" * len(s)
    return s[:keep] + "*" * (len(s) - keep * 2) + s[-keep:]
