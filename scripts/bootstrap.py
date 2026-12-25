#!/usr/bin/env python3
"""首次部署初始化：生成 .env（随机管理员密码与 Fernet 密钥），不覆盖已有文件。"""
import base64
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / ".env"
TEMPLATE = ROOT / ".env.example"


def main() -> int:
    if TARGET.exists():
        print(f"{TARGET} 已存在，未做修改。")
        print("如需查看初始管理员密码：grep '^ADMIN_PASSWORD=' .env")
        return 0
    if not TEMPLATE.exists():
        print("缺少 .env.example", file=sys.stderr)
        return 1

    password = secrets.token_urlsafe(18)
    fernet_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    text = TEMPLATE.read_text(encoding="utf-8")
    text = text.replace("change-me-to-a-long-random-password", password)
    text = text.replace("replace-with-a-generated-fernet-key", fernet_key)
    TARGET.write_text(text, encoding="utf-8", newline="\n")
    try:
        os.chmod(TARGET, 0o600)
    except OSError:
        pass

    print(f"已生成 {TARGET}")
    print(f"初始管理员密码：{password}")
    print("请妥善保存 .env 与 FERNET_KEY；两者都不要提交到版本库。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
