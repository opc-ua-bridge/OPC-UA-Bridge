# -*- coding: utf-8 -*-
r"""
控制台中文安全输出（供bat 子脚本共用）
==================================================
背景：Python 3.6+ 在 Windows 控制台上遵循 PEP 528，
sys.stdout 会用 WriteConsoleW 直接写宽字符，绕过 OEM/ANSI 代码页；
而 bat 侧 chcp 936 后 cmd 又按 GBK 解读子进程字节流。
两套机制冲突 -> 中文显示成问号。

解决：直接调用 kernel32.WriteConsoleW 写 UTF-16 宽字符，
      完全不经过任何代码页转换，任何 chcp 设置下都正确。
      没有真实控制台时（重定向/管道）自动退回按编码写字节。
"""
import io
import os
import sys

_k32 = None
_hout = None


def _console():
    """返回 (WriteConsoleW 函数, 控制台句柄)；非真实控制台则 (False, None)

    关键：仅 GetStdHandle 成功不够——重定向/管道时它也返回有效句柄，
    但 WriteConsoleW 会失败。必须再用 GetConsoleMode 确认是真控制台。
    """
    global _k32, _hout
    if _k32 is not None:
        return _k32, _hout
    try:
        import ctypes
        k = ctypes.windll.kernel32
        k.GetStdHandle.restype = ctypes.c_void_p
        k.GetStdHandle.argtypes = [ctypes.c_uint32]
        k.WriteConsoleW.restype = ctypes.c_int
        k.WriteConsoleW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                    ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p]
        k.GetConsoleMode.restype = ctypes.c_int
        k.GetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

        raw = k.GetStdHandle(-11)   # STD_OUTPUT_HANDLE
        invalid = ctypes.c_void_p(-1).value
        if not raw or raw == invalid:
            _k32, _hout = False, None
            return _k32, _hout

        h = ctypes.c_void_p(raw)
        mode = ctypes.c_uint32()
        if not k.GetConsoleMode(h, ctypes.byref(mode)):
            # 不是控制台（文件/管道重定向）
            _k32, _hout = False, None
            return _k32, _hout

        _k32, _hout = k, h
    except Exception:
        _k32, _hout = False, None
    return _k32, _hout


def _encode_bytes(text):
    """无控制台时的备用编码：显式 gbk，否则按stdout 编码"""
    force = (os.environ.get('REPORT_ENC') or '').lower()
    enc = force or (getattr(sys.stdout, 'encoding', None) or '').lower()
    if enc.startswith('utf-8') or enc.startswith('utf8') or enc == '':
        enc = 'gbk'
    return text.encode(enc, errors='replace')


def write(text):
    """把文本写到控制台，优先宽字符 API（无乱码）"""
    if not text:
        return
    k, h = _console()
    if k:
        buf = text.replace('\r\n', '\n').replace('\n', '\r\n')
        try:
            if k.WriteConsoleW(h, buf, len(buf), None, None):
                return
        except Exception:
            pass
    buf = getattr(sys.stdout, 'buffer', None)
    if buf is not None:
        buf.write(_encode_bytes(text))
        buf.flush()
    else:
        sys.stdout.write(text)
        sys.stdout.flush()


def writeln(text=''):
    write(text + '\n')


def warn(text):
    """写 stderr（同样走宽字符）"""
    k, _ = _console()
    if k:
        try:
            import ctypes
            k.GetStdHandle.restype = ctypes.c_void_p
            herr = ctypes.c_void_p(k.GetStdHandle(-12))
            if herr:
                k.WriteConsoleW(herr, text + '\r\n', len(text) + 2, None, None)
                return
        except Exception:
            pass
    sys.stderr.write(text + '\n')
    sys.stderr.flush()