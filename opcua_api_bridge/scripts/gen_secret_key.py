# -*- coding: utf-8 -*-
"""一键生成 SECRET_KEY 并写入 .env（用户双击 生成密钥.bat 运行）。

- 零第三方依赖（仅标准库 secrets/pathlib），系统 Python 或 venv 均可跑。
- 密钥只在用户本机生成并写入本机 .env，不经过任何人/任何聊天窗口。
- 用法：gen_secret_key.py --write（写入 .env）；不带参数则仅显示。
"""
import argparse
import pathlib
import secrets

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="写入 .env 的 SECRET_KEY= 行")
    args = ap.parse_args()

    key = secrets.token_urlsafe(48)
    line = "SECRET_KEY=" + key
    print("=" * 46)
    print(line)
    print("=" * 46)
    print("↑ 复制这一行填入 .env（若下方显示已自动写入则无需手填）")

    if not args.write:
        return 0

    env_path = pathlib.Path(__file__).resolve().parent.parent / ".env"
    if not env_path.exists():
        print()
        print("[未找到 .env] 路径：" + str(env_path))
        print("请先把 .env.example 复制一份并改名为 .env，然后再次双击本工具，密钥会自动写入。")
        print("也可以现在手动把上面那行粘贴进 .env。")
        return 0

    try:
        text = env_path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        text = env_path.read_text(encoding="gbk", errors="replace")

    out, replaced = [], False
    for raw in text.splitlines():
        if raw.strip().startswith("SECRET_KEY="):
            out.append(line)
            replaced = True
        else:
            out.append(raw)
    if not replaced:
        out.append(line)

    env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    print()
    print("[OK] 已写入 .env 的 SECRET_KEY：" + str(env_path))
    print("     重启 OPCUABridge 服务后生效。")
    print("     保管提醒：这把密钥等同于系统钥匙，不要发给任何人（包括 AI 聊天窗口）。")
    return 0

if __name__ == "__main__":
    sys_exit = main()
    raise SystemExit(sys_exit)
