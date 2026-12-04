#!/usr/bin/env python3
"""仪表故障周报 → 企业微信群机器人 Webhook 推送。

推送内容：
  1) markdown 摘要（从周报 HTML 自动提取"一句话结论"与关键数字）
  2) 完整 HTML 报告文件（企业微信 file 消息，20MB 以内）

依赖：仅 Python 标准库（环境无 requests）。
密钥：从 opcua_api_bridge/.env 读取 WECOM_WEBHOOK_KEY，该文件已被 gitignore 排除。

用法：
  python scripts/wecom_webhook_push.py --report reports/instrument_fault_weekly_xxx.html
  python scripts/wecom_webhook_push.py --report <path> --dry-run        # 只预览，不发
  python scripts/wecom_webhook_push.py --report <path> --text "自定义摘要"  # 覆盖摘要
  python scripts/wecom_webhook_push.py --report <path> --no-file        # 只发摘要，不发文件

退出码：0 成功；1 参数/文件错误；2 密钥缺失；3 推送失败。
"""
from __future__ import annotations

import argparse
import html as html_lib
import json
import os
import re
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

SEND_URL = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
UPLOAD_URL = "https://qyapi.weixin.qq.com/cgi-bin/webhook/upload_media"
MAX_FILE_BYTES = 20 * 1024 * 1024  # 企业微信机器人文件大小上限 20MB
TIMEOUT = 30

# 脚本位于 opcua_api_bridge/scripts/，.env 在上一级
BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BASE_DIR / ".env"


def load_key() -> str:
    """优先环境变量，其次 .env 文件。"""
    key = os.environ.get("WECOM_WEBHOOK_KEY", "").strip()
    if key:
        return key
    if not ENV_FILE.exists():
        return ""
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            if k.strip() == "WECOM_WEBHOOK_KEY":
                return v.strip()
    return ""


def _clean(text: str) -> str:
    """去 HTML 标签、反转义、压缩空白。"""
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def extract_summary(report_path: Path) -> tuple[str, str]:
    """从周报 HTML 提取 (标题, markdown 摘要)。"""
    src = report_path.read_text(encoding="utf-8", errors="replace")

    m = re.search(r"<title>(.*?)</title>", src, re.S | re.I)
    title = _clean(m.group(1)) if m else report_path.stem

    # 一句话结论：class="plain" 区块
    plain = ""
    m = re.search(r'<div class="plain"[^>]*>(.*?)</div>\s*</div>', src, re.S | re.I)
    if not m:
        m = re.search(r'<div class="plain"[^>]*>(.*?)</div>', src, re.S | re.I)
    if m:
        plain = _clean(m.group(1))

    # 关键数字：kpi 区块中每个 .box 的 .v 和 .l（按出现顺序一一配对，避免嵌套 div 干扰）
    values = [_clean(x) for x in re.findall(r'<div class="v[^"]*"[^>]*>(.*?)</div>', src, re.S | re.I)]
    labels = [_clean(x) for x in re.findall(r'<div class="l"[^>]*>(.*?)</div>', src, re.S | re.I)]
    kpis: list[tuple[str, str]] = list(zip(values, labels))

    lines = [f"# {title}", ""]
    if plain:
        lines.append(f"> {plain}")
        lines.append("")
    if kpis:
        lines.append("**关键数字**")
        for value, label in kpis:
            lines.append(f"- **{value}**：{label}")
        lines.append("")
    lines.append("详细内容请查看随附的 HTML 报告文件。")
    return title, "\n".join(lines)


def api_post(url: str, payload: dict) -> dict:
    """发送 JSON POST，返回企业微信响应。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json; charset=utf-8"}
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {body[:200]}") from exc


def upload_file(url: str, file_path: Path) -> str:
    """上传文件获取 media_id（multipart/form-data）。"""
    boundary = "----WeCom" + uuid.uuid4().hex
    filename = file_path.name.encode("ascii", "ignore").decode() or "report.html"
    content = file_path.read_bytes()
    body = b"".join(
        [
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="media"; filename="{filename}"\r\n'.encode(),
            b"Content-Type: application/octet-stream\r\n\r\n",
            content,
            f"\r\n--{boundary}--\r\n".encode(),
        ]
    )
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body_text = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"上传 HTTP {exc.code}: {body_text[:200]}") from exc
    if result.get("errcode") != 0 or not result.get("media_id"):
        raise RuntimeError(f"上传失败: {result}")
    return result["media_id"]


def main() -> int:
    parser = argparse.ArgumentParser(description="推送仪表故障周报到企业微信群")
    parser.add_argument("--report", required=True, help="HTML 报告文件路径")
    parser.add_argument("--text", help="自定义 markdown 摘要（覆盖自动提取）")
    parser.add_argument("--no-file", action="store_true", help="只发摘要，不发送 HTML 文件")
    parser.add_argument("--dry-run", action="store_true", help="只预览摘要，不实际推送")
    args = parser.parse_args()

    report = Path(args.report).resolve()
    if not report.is_file():
        print(f"[错误] 报告文件不存在: {report}", file=sys.stderr)
        return 1
    if report.suffix.lower() not in (".html", ".htm"):
        print(f"[错误] 报告文件不是 HTML: {report}", file=sys.stderr)
        return 1
    if report.stat().st_size > MAX_FILE_BYTES:
        print(f"[错误] 文件超过 20MB 上限: {report.stat().st_size} bytes", file=sys.stderr)
        return 1

    title, auto_summary = extract_summary(report)
    summary = args.text.strip() if args.text else auto_summary

    if args.dry_run:
        print(f"[预览] 标题: {title}")
        print("--- markdown 摘要 ---")
        print(summary)
        print("--- 预览结束（未推送）---")
        return 0

    key = load_key()
    if not key:
        print(f"[错误] 未找到 WECOM_WEBHOOK_KEY（环境变量或 {ENV_FILE}）", file=sys.stderr)
        return 2
    send_url = f"{SEND_URL}?key={key}"
    upload_url = f"{UPLOAD_URL}?key={key}&type=file"

    try:
        r1 = api_post(send_url, {"msgtype": "markdown", "markdown": {"content": summary}})
        if r1.get("errcode") != 0:
            raise RuntimeError(f"摘要推送失败: {r1}")
        print(f"[OK] 摘要已推送（{title}）")

        if not args.no_file:
            media_id = upload_file(upload_url, report)
            r2 = api_post(send_url, {"msgtype": "file", "file": {"media_id": media_id}})
            if r2.get("errcode") != 0:
                raise RuntimeError(f"文件推送失败: {r2}")
            print(f"[OK] HTML 报告已推送（{report.name}）")
    except Exception as exc:
        print(f"[错误] 推送失败: {exc}", file=sys.stderr)
        return 3

    print("[完成] 企业微信群推送成功")
    return 0


if __name__ == "__main__":
    sys.exit(main())
