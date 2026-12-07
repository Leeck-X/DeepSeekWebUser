#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""环境与配置自检（维护用）。

只读检查，不启动服务、不改文件；发现问题时给出处理建议。
用法：
  python doctor.py
  python doctor.py --port 8788 --key sk-webds
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REQUIRED = ["server.py", "dslog.py", "panel.py", "agent.py",
            "deepseek_bridge.user.js", "start.bat", "panel.bat", "launcher.bat"]
TESTS = ["test_rollover.py", "test_api.py", "test_agent.py", "test_panel.py"]
GENERATED_TXT = {"last_summary.txt"}


class Report:
    def __init__(self):
        self.fails = 0
        self.warns = 0

    def ok(self, msg):
        print("  ✓ " + msg)

    def warn(self, msg, tip=""):
        self.warns += 1
        print("  ! " + msg)
        if tip:
            print("      → " + tip)

    def fail(self, msg, tip=""):
        self.fails += 1
        print("  ✗ " + msg)
        if tip:
            print("      → " + tip)


def check_python(r: Report):
    print("1. Python 环境")
    v = sys.version_info
    if v >= (3, 8):
        r.ok(f"Python {v.major}.{v.minor}.{v.micro}")
    else:
        r.fail(f"Python {v.major}.{v.minor} 过旧", "需要 3.8 或更高版本")
    if os.name == "nt":
        r.ok("Windows 平台，CREATE_NO_WINDOW 可用")


def check_files(r: Report):
    print("2. 必需文件")
    missing = [n for n in REQUIRED if not os.path.isfile(os.path.join(HERE, n))]
    if missing:
        r.fail("缺少文件：" + ", ".join(missing), "确认没有漏解压，或从发布包重新复制")
    else:
        r.ok(f"{len(REQUIRED)} 个核心文件齐全")
    missing_tests = [n for n in TESTS if not os.path.isfile(os.path.join(HERE, n))]
    if missing_tests:
        r.warn("缺少测试文件：" + ", ".join(missing_tests))
    else:
        r.ok(f"{len(TESTS)} 个测试文件齐全")


def check_tk(r: Report):
    print("3. Tk 控制台")
    try:
        import tkinter
        r.ok(f"tkinter 可用（Tk {tkinter.TkVersion}）")
    except Exception as e:
        r.fail(f"tkinter 不可用：{e}", "安装带 Tcl/Tk 的 Python；或用 start.bat 只跑网关")


def check_role(r: Report):
    print("4. 角色设定")
    role_file = os.path.join(HERE, "roleplay_prompt.txt")
    name, text = "", ""
    if os.path.isfile(role_file):
        name = os.path.basename(role_file)
        try:
            with open(role_file, encoding="utf-8") as f:
                text = f.read().strip()
        except Exception as e:
            r.fail(f"读取 {name} 失败：{e}")
            return
        if text:
            r.ok(f"{name}（{len(text)} 字）")
        else:
            r.warn(f"{name} 是空文件", "补上角色设定，或删掉它改选其它 txt")
        return

    cands = []
    try:
        for n in os.listdir(HERE):
            if n.lower().endswith(".txt") and n.lower() not in GENERATED_TXT:
                p = os.path.join(HERE, n)
                if os.path.isfile(p):
                    cands.append(p)
    except OSError as e:
        r.fail(f"列目录失败：{e}")
        return
    if not cands:
        r.warn("没有 txt 设定", "纯转发模式也能用；需要角色时放一个 roleplay_prompt.txt")
        return
    newest = max(cands, key=os.path.getmtime)
    try:
        with open(newest, encoding="utf-8") as f:
            text = f.read().strip()
    except Exception as e:
        r.fail(f"读取 {os.path.basename(newest)} 失败：{e}")
        return
    if text:
        r.ok(f"将使用 {os.path.basename(newest)}（{len(text)} 字）")
    else:
        r.warn(f"{os.path.basename(newest)} 是空文件")


def check_logs(r: Report):
    print("5. 日志")
    try:
        import dslog
        path = dslog.event_path()
    except Exception as e:
        r.fail(f"无法导入 dslog.py：{e}")
        return
    if not os.access(os.path.dirname(path) or HERE, os.W_OK):
        r.fail(f"日志目录不可写：{os.path.dirname(path) or HERE}",
               "检查文件夹权限，或用 DS_LOG_FILE 换到可写目录")
        return
    size = os.path.getsize(path) if os.path.isfile(path) else 0
    if size:
        r.ok(f"{os.path.basename(path)} 已存在（{size / 1024:.1f} KB）")
    else:
        r.ok(f"{os.path.basename(path)} 可写（尚未产生日志）")
    rotated = path + ".1"
    if os.path.isfile(rotated):
        r.warn(f"存在轮转文件 {os.path.basename(rotated)}",
               "需要旧记录时先备份；不需要可删除")
    if size:
        try:
            with open(path, "rb") as f:
                f.seek(max(0, size - 8192))
                lines = [x for x in f.read().splitlines() if x.strip()]
            if lines:
                json.loads(lines[-1].decode("utf-8", "replace"))
                r.ok("最后一条日志是合法 JSON")
            else:
                r.warn("日志文件没有有效行")
        except Exception as e:
            r.warn(f"最后一条日志解析失败：{e}", "文件可能正在写入；持续出现则清空日志")


def check_settings(r: Report):
    print("6. 控制台设置")
    path = os.path.join(HERE, "panel_settings.json")
    if not os.path.isfile(path):
        r.ok("尚未保存设置（首次打开面板后生成）")
        return
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            r.ok(f"panel_settings.json 合法（{len(data)} 项）")
        else:
            r.warn("panel_settings.json 不是对象", "删除后由面板重新生成")
    except Exception as e:
        r.warn(f"panel_settings.json 解析失败：{e}", "删除后由面板重新生成")


def check_userscript(r: Report):
    print("7. 油猴脚本")
    path = os.path.join(HERE, "deepseek_bridge.user.js")
    if not os.path.isfile(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            head = f.read(2000)
        version = next((ln.split("@version")[1].strip()
                        for ln in head.splitlines() if "@version" in ln), "")
        if version:
            r.ok(f"脚本版本 {version}")
        if "chat.deepseek.com" not in head:
            r.warn("脚本未声明 chat.deepseek.com 匹配规则")
    except Exception as e:
        r.warn(f"读取脚本失败：{e}")


def check_gateway(r: Report, host: str, port: int, key: str):
    print("8. 端口与网关")
    try:
        with socket.socket() as s:
            s.settimeout(0.6)
            in_use = s.connect_ex((host, port)) == 0
    except OSError as e:
        r.warn(f"无法检测端口 {port}：{e}")
        return
    if not in_use:
        with socket.socket() as s:
            try:
                s.bind((host, port))
                r.ok(f"{host}:{port} 空闲，可以启动网关")
            except OSError as e:
                r.warn(f"端口 {port} 不可用：{e}", "换 DS_WEB_PORT 或关闭占用程序")
        return
    try:
        req = urllib.request.Request(
            f"http://{host}:{port}/status",
            headers={"Authorization": "Bearer " + key, "X-Bridge-Key": key})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        online = bool((data.get("bridge") or {}).get("online"))
        r.ok(f"网关已在运行 v{data.get('version')}，浏览器桥"
             + ("在线" if online else "离线"))
        if not online:
            r.warn("浏览器桥离线", "打开 DeepSeek 网页，油猴面板点“启动”")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            r.fail("端口被网关占用，但 Key 不一致", "检查 DS_WEB_KEY / 面板里的 Key")
        else:
            r.warn(f"端口被占用，/status 返回 HTTP {e.code}")
    except Exception as e:
        r.warn(f"端口被其它程序占用或网关无响应（{e}）",
               "确认不是旧实例；必要时换个端口")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="DeepSeek WebAgent 环境自检")
    ap.add_argument("--host", default=os.environ.get("DS_WEB_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("DS_WEB_PORT", "8788")))
    ap.add_argument("--key", default=os.environ.get("DS_WEB_KEY", "sk-webds"))
    args = ap.parse_args(argv)

    print("=" * 58)
    print("  DeepSeek WebAgent 环境自检")
    print(f"  目录：{HERE}")
    print("=" * 58)
    r = Report()
    try:
        check_python(r)
        check_files(r)
        check_tk(r)
        check_role(r)
        check_logs(r)
        check_settings(r)
        check_userscript(r)
        check_gateway(r, args.host, args.port, args.key)
    except KeyboardInterrupt:
        print("\n已取消")
        return 130
    print("-" * 58)
    if r.fails:
        print(f"发现 {r.fails} 个问题、{r.warns} 个提醒，请按上面的建议处理。")
        return 1
    if r.warns:
        print(f"自检完成：{r.warns} 个提醒，无阻塞问题。")
        return 0
    print("自检通过，环境正常。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
