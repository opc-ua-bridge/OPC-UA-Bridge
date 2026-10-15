# -*- coding: utf-8 -*-
r"""
bat 安全执行包装器（解决中文乱码 + 避免命令行转义问题）
==================================================
用法一（推荐）：python scripts\gbk_wrap.py --cmdfile <命令文件>
    命令文件（UTF-8）第 1 行 = 被执行的脚本路径，其后每行 = 一个参数。
    这样中文参数（含空格、引号、!）完全不经 cmd 展开，零转义风险。

用法二：python scripts\gbk_wrap.py <脚本.py> [参数...]
    兼容原有调用方式。

背景：本机启用了 Windows UTF-8 模式，Python 3.13 的 stdout 强制按 UTF-8 输出，
而 cmd 控制台按 GBK(936) 解读子进程字节流 -> 中文直接输出必然乱码。
本包装器把子进程输出转成 GBK 字节写到自己的 stdout，bat 侧 `> 文件` + `type`
即可正常显示（该路径已实测）。

退出码：透传被调脚本。
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def _run(argv):
    env = dict(os.environ)
    env['PYTHONIOENCODING'] = 'utf-8'
    env['PYTHONUTF8'] = '1'
    return subprocess.run([sys.executable] + argv,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          cwd=ROOT, env=env)


def _read_cmdfile(path):
    """读命令文件。bat 的 echo 写出的是 GBK，编辑器保存的多为 UTF-8，两者都兼容。"""
    raw = open(path, 'rb').read()
    text = None
    for enc in ('utf-8-sig', 'utf-8', 'gbk', 'mbcs'):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw.decode('utf-8', errors='replace')

    lines = [l.strip().lstrip('﻿') for l in text.replace('\r\n', '\n').split('\n')]
    lines = [l for l in lines if l]
    if not lines:
        return None
    return [lines[0]] + lines[1:]


def main(argv):
    if len(argv) < 2:
        sys.stderr.write('usage: gbk_wrap.py --cmdfile <file> | <script.py> [args...]\n')
        return 2

    if argv[1] == '--cmdfile':
        if len(argv) < 3:
            sys.stderr.write('error: --cmdfile 需要文件路径\n')
            return 2
        cmd = _read_cmdfile(argv[2])
        if not cmd:
            sys.stderr.write('error: 命令文件为空或格式不对\n')
            return 2
    else:
        cmd = argv[1:]

    try:
        p = _run(cmd)
        text = (p.stdout or b'').decode('utf-8', errors='replace')
        rc = p.returncode
    except Exception as e:
        text = '[错误] 无法执行 %s : %s\n' % (cmd[0], e)
        rc = 1

    buf = getattr(sys.stdout, 'buffer', None)
    if buf is not None:
        buf.write(text.encode('gbk', errors='replace'))
        buf.flush()
    else:
        sys.stdout.write(text)
        sys.stdout.flush()

    return rc


if __name__ == '__main__':
    sys.exit(main(sys.argv))