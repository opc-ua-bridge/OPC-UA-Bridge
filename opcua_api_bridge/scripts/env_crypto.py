# -*- coding: utf-8 -*-
"""
.env 加解密工具

用途：把含密钥和明文密码的 .env 加密成 .env.enc 后再提交到代码仓库，
     使公开仓库里也能安全保存完整配置备份（换机时下载解密即可）。

算法：PBKDF2-HMAC-SHA256 派生密钥（48 万次迭代）+ Fernet(AES-128-CBC + HMAC-SHA256)
     每个文件使用独立随机盐，密文自带完整性校验，密码错误会直接报错。

用法：
    python scripts/env_crypto.py encrypt    # .env      -> .env.enc（需输入密码）
    python scripts/env_crypto.py decrypt    # .env.enc  -> .env（需输入密码）

安全说明：
    - 本脚本只含算法，不含任何密钥或密码，可安全提交到公开仓库
    - 加密强度取决于你设的密码，请把密码记在密码管理器或纸质介质上
    - 密码丢失无法恢复，只能重新生成配置
"""

import os
import sys
import json
import base64
import hashlib
import secrets
import getpass
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

ITERATIONS = 480_000  # PBKDF2 迭代次数，越高越抗暴力破解（当前约 0.3 秒）
SCRIPT_DIR = Path(__file__).resolve().parent
BASE_DIR = SCRIPT_DIR.parent
PLAIN_FILE = BASE_DIR / ".env"
CIPHER_FILE = BASE_DIR / ".env.enc"


def _derive_key(password: str, salt: bytes) -> bytes:
    """由密码和盐派生 Fernet 密钥"""
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ITERATIONS, dklen=32)
    return base64.urlsafe_b64encode(dk)


def encrypt():
    if not PLAIN_FILE.exists():
        print(f"[错误] 找不到 {PLAIN_FILE}")
        return 1

    # 支持用环境变量传密码（便于脚本化）；未设置则交互式输入
    password = os.environ.get("ENV_CRYPTO_PASSWORD", "")
    if password:
        print("[提示] 使用环境变量中的密码")
    else:
        password = getpass.getpass("设置加密密码（输入时不显示）: ")
        if not password:
            print("[错误] 密码不能为空")
            return 1
        password2 = getpass.getpass("再次确认密码: ")
        if password != password2:
            print("[错误] 两次输入的密码不一致")
            return 1

    salt = secrets.token_bytes(16)  # 密码学安全随机数
    key = _derive_key(password, salt)
    token = Fernet(key).encrypt(PLAIN_FILE.read_bytes())

    payload = {
        "algo": "PBKDF2-HMAC-SHA256+Fernet",
        "iterations": ITERATIONS,
        "salt": salt.hex(),
        "data": base64.b64encode(token).decode("ascii"),
    }
    CIPHER_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"[完成] 已生成 {CIPHER_FILE.name}（{CIPHER_FILE.stat().st_size} 字节）")
    print("[提醒] 请把密码妥善保管，丢失后无法恢复")
    return 0


def decrypt():
    if not CIPHER_FILE.exists():
        print(f"[错误] 找不到 {CIPHER_FILE}")
        return 1

    password = os.environ.get("ENV_CRYPTO_PASSWORD", "") or getpass.getpass("输入解密密码: ")
    try:
        payload = json.loads(CIPHER_FILE.read_text(encoding="utf-8"))
        salt = bytes.fromhex(payload["salt"])
        token = base64.b64decode(payload["data"])
        key = _derive_key(password, salt)
        plain = Fernet(key).decrypt(token)
    except InvalidToken:
        print("[错误] 密码错误，或文件已损坏")
        return 1
    except Exception as e:
        print(f"[错误] 解密失败: {e}")
        return 1

    if PLAIN_FILE.exists():
        ans = input(f"[警告] {PLAIN_FILE.name} 已存在，覆盖它？(y/N): ").strip().lower()
        if ans != "y":
            print("[取消] 未覆盖")
            return 1

    PLAIN_FILE.write_bytes(plain)
    print(f"[完成] 已还原 {PLAIN_FILE.name}（{len(plain)} 字节）")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "encrypt":
        sys.exit(encrypt())
    elif cmd == "decrypt":
        sys.exit(decrypt())
    else:
        print(__doc__)
        sys.exit(1)
