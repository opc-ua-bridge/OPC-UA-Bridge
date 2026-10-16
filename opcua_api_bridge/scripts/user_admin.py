"""看板账号命令行管理工具（应急后门）。

用途：所有人把密码忘了、或者 admin 被误删、或者某人手机丢了要解绑动态口令时，
不用改代码也不用去翻 18GB 的历史库，直接在本机命令行上改 data/users.db。

== 注意 ==
本脚本直接改库，不受 Web 登录防爆破和权限约束 —— 能登这台服务器的人才能用它。
服务不需要重启，改完立即生效。

用法（在 opcua_api_bridge 目录下执行，用服务的那个 venv）::

    D:\\opcua_venv\\Scripts\\python.exe scripts\\user_admin.py list
    D:\\opcua_venv\\Scripts\\python.exe scripts\\user_admin.py reset admin
    D:\\opcua_venv\\Scripts\\python.exe scripts\\user_admin.py reset admin --no-force
    D:\\opcua_venv\\Scripts\\python.exe scripts\\user_admin.py add zhangsan --role viewer --name "张三/甲班"
    D:\\opcua_venv\\Scripts\\python.exe scripts\\user_admin.py del zhangsan
    D:\\opcua_venv\\Scripts\\python.exe scripts\\user_admin.py disable zhangsan
    D:\\opcua_venv\\Scripts\\python.exe scripts\\user_admin.py enable  zhangsan
    D:\\opcua_venv\\Scripts\\python.exe scripts\\user_admin.py untotp zhangsan
"""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.auth import users as store  # noqa: E402


def _read_new_password(twice: bool = True) -> str:
    while True:
        pw = getpass.getpass("新密码：")
        if len(pw) < store.MIN_PASSWORD_LEN:
            print(f"  密码至少 {store.MIN_PASSWORD_LEN} 位，重来。")
            continue
        if twice and getpass.getpass("再输一次：") != pw:
            print("  两次不一致，重来。")
            continue
        return pw


def cmd_list(_args) -> int:
    rows = store.list_users()
    if not rows:
        print("（users.db 里没有任何账号，下次服务启动时会自动从 .env 建出管理员）")
        return 0
    print(f"{'账号':<16}{'角色':<8}{'状态':<6}{'动态口令':<8}{'姓名/岗位':<16}最近登录")
    print("-" * 78)
    for u in rows:
        last = "-"
        if u["last_login_at"]:
            import time as _t
            last = _t.strftime("%Y-%m-%d %H:%M", _t.localtime(u["last_login_at"]))
        print(f"{u['username']:<16}{u['role']:<8}"
              f"{'启用' if u['active'] else '禁用':<6}"
              f"{'已绑' if u['totp_bound'] else '未绑':<8}"
              f"{(u['display_name'] or '-'):<16}{last}")
    return 0


def cmd_reset(args) -> int:
    if not store.get_user(args.username):
        print(f"账号 {args.username} 不存在。")
        return 1
    print(f"重置【{args.username}】的密码")
    pw = _read_new_password()
    store.set_password(args.username, pw, force_change=args.force)
    print(f"已重置。{'该账号下次登录后会被提示改密码。' if args.force else ''}")
    return 0


def cmd_add(args) -> int:
    name = args.username
    if args.password:
        pw = args.password
    else:
        print(f"新建账号【{name}】")
        pw = _read_new_password()
    try:
        store.create_user(name, pw, args.role, args.name or "")
    except ValueError as e:
        print(f"失败：{e}")
        return 1
    print(f"已创建 {name}（{args.role}）。")
    return 0


def cmd_del(args) -> int:
    u = store.get_user(args.username)
    if not u:
        print(f"账号 {args.username} 不存在。")
        return 1
    if u["role"] == store.ROLE_ADMIN and store.admin_count() <= 1:
        print("至少保留一个管理员。")
        return 1
    if input(f"确认删除【{args.username}】？输入 yes 继续：").strip().lower() != "yes":
        print("已取消。")
        return 0
    store.delete_user(args.username)
    print("已删除。")
    return 0


def _set_active(args, active: bool) -> int:
    if not store.get_user(args.username):
        print(f"账号 {args.username} 不存在。")
        return 1
    store.set_active(args.username, active)
    print(f"账号 {args.username} 已{'启用' if active else '禁用'}。")
    return 0


def cmd_untotp(args) -> int:
    if not store.get_user(args.username):
        print(f"账号 {args.username} 不存在。")
        return 1
    store.set_totp_secret(args.username, "")
    print(f"【{args.username}】的动态口令已解绑，现在登录只要密码。")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="看板账号管理（直接改 data/users.db）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="列出所有账号").set_defaults(func=cmd_list)

    sp = sub.add_parser("reset", help="重置某人密码（忘记密码时用）")
    sp.add_argument("username")
    sp.add_argument("--no-force", dest="force", action="store_false",
                    help="不强制下次登录改密码")
    sp.set_defaults(func=cmd_reset, force=True)

    sp = sub.add_parser("add", help="新建账号")
    sp.add_argument("username")
    sp.add_argument("--password", help="不填则交互式输入（推荐）")
    sp.add_argument("--role", default="viewer", choices=["viewer", "admin"])
    sp.add_argument("--name", default="", help="姓名/岗位")
    sp.set_defaults(func=cmd_add)

    sp = sub.add_parser("del", help="删除账号")
    sp.add_argument("username")
    sp.set_defaults(func=cmd_del)

    sp = sub.add_parser("disable", help="禁用账号（停用但不删，保留痕迹）")
    sp.add_argument("username")
    sp.set_defaults(func=lambda a: _set_active(a, False))

    sp = sub.add_parser("enable", help="启用账号")
    sp.add_argument("username")
    sp.set_defaults(func=lambda a: _set_active(a, True))

    sp = sub.add_parser("untotp", help="强制解绑动态口令（手机丢了用）")
    sp.add_argument("username")
    sp.set_defaults(func=cmd_untotp)

    args = p.parse_args()
    store.init_user_db()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
