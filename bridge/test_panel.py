#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
控制台依赖的自测（零依赖，不需要 tkinter / 浏览器）。

覆盖：
  1. dslog 记录字段完整（时间/级别/来源/行为/标签/属性/进程/线程）
  2. 级别 / 来源 / 标签 / 关键词过滤
  3. Tailer 增量读取、追加、清空与半行缓冲
  4. clear() 清空文件
  5. server.status_snapshot() 的字段与面板所需键

用法：python test_panel.py
"""

import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
check_error = []


def check(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg)
    if not cond:
        raise SystemExit(1)


def load_dslog():
    spec = importlib.util.spec_from_file_location(
        "dslog_under_test", os.path.join(HERE, "dslog.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_records_and_filters(dslog, tmp):
    print("1. 记录字段与过滤")
    dslog.configure(os.path.join(tmp, "events.jsonl"), max_memory=100)
    rec = dslog.emit("INFO", "server", "chat.request", "收到请求",
                     tags=["http", "request"], token="sk-x", nested={"a": 1})
    need = {"v", "seq", "ts", "time", "lvl", "level", "source", "action",
            "tags", "message", "attrs", "pid", "thread"}
    check(need.issubset(rec), "记录包含全部基础字段")
    check(rec["level"] == "INFO" and rec["lvl"] == 20, "级别名与数值对应")
    check(rec["attrs"]["token"] == "sk-x" and rec["attrs"]["nested"] == {"a": 1},
          "自定义属性完整保留")
    check(rec["pid"] == os.getpid() and rec["thread"], "记录了进程与线程")
    check("." in rec["time"] and ":" in rec["time"], "时间精确到毫秒")

    dslog.emit("WARN", "bridge", "bridge.lag", "桥响应变慢",
               tags=["bridge", "slow"], job="abcd1234")
    dslog.emit("ERROR", "agent", "agent.tool_error", "命令失败",
               tags=["agent", "error"], error="boom")

    check(len(dslog.recent(limit=10)) == 3, "recent 返回全部记录")
    check(len(dslog.recent(levels=["WARN"])) == 1, "按级别过滤")
    check(len(dslog.recent(sources=["agent"])) == 1, "按来源过滤")
    check(len(dslog.recent(tags=["bridge"])) == 1, "按标签过滤")
    check(len(dslog.recent(q="boom")) == 1, "关键词能搜到属性值")
    check(len(dslog.recent(q="收到请求")) == 1, "关键词能搜到消息正文")
    check(len(dslog.recent(levels=["INFO", "ERROR"])) == 2, "级别可多选")
    check(len(dslog.recent(sources=["nobody"])) == 0, "无匹配时返回空")


def test_tailer(dslog, tmp):
    print("2. Tailer 增量读取")
    path = os.path.join(tmp, "tail.jsonl")
    with open(path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"time": "2026-11-22 10:00:00.000", "level": "INFO",
                            "source": "panel", "action": "a", "message": "第一行"},
                           ensure_ascii=False) + "\n")

    tail = dslog.Tailer(path, history_bytes=1024 * 1024)
    first = tail.poll_once()
    check(len(first) == 1 and first[0]["message"] == "第一行", "首次读取已有记录")
    check(tail.poll_once() == [], "没有新内容时返回空")

    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"time": "2026-11-22 10:00:01.000", "level": "WARN",
                            "source": "bridge", "action": "b", "message": "第二行"},
                           ensure_ascii=False) + "\n")
    second = tail.poll_once()
    check(len(second) == 1 and second[0]["source"] == "bridge", "只返回新增记录")

    # 半行：写入不完整的一行，下一次补齐后才产出
    with open(path, "a", encoding="utf-8") as f:
        f.write('{"time": "2026-11-22 10:00:02.000", "level": "ERROR"')
    check(tail.poll_once() == [], "不完整的半行先缓冲，不产出")
    with open(path, "a", encoding="utf-8") as f:
        f.write(', "source": "agent", "action": "c", "message": "第三行"}\n')
    third = tail.poll_once()
    check(len(third) == 1 and third[0]["message"] == "第三行", "补齐后完整产出")

    # 文件被 truncate（模拟清空）
    with open(path, "w", encoding="utf-8"):
        pass
    check(tail.poll_once() == [], "清空后不报错也不产出旧内容")
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"time": "2026-11-22 10:00:03.000", "level": "INFO",
                            "source": "panel", "action": "d", "message": "清空后"},
                           ensure_ascii=False) + "\n")
    after = tail.poll_once()
    check(len(after) == 1 and after[0]["message"] == "清空后", "清空后能读到新记录")


def test_clear(dslog, tmp):
    print("3. clear() 清空文件与内存")
    path = os.path.join(tmp, "clear.jsonl")
    dslog.configure(path)
    dslog.emit("INFO", "panel", "x", "会被清掉")
    check(os.path.getsize(path) > 0, "写入后有内容")
    dslog.clear()
    check(os.path.getsize(path) == 0, "clear 后文件为空")
    check(dslog.recent(limit=10) == [], "clear 后内存也为空")


def test_status_snapshot(tmp):
    print("4. server.status_snapshot()")
    code = os.path.join(tmp, "server_copy.py")
    shutil.copy(os.path.join(HERE, "server.py"), code)
    shutil.copy(os.path.join(HERE, "dslog.py"), os.path.join(tmp, "dslog.py"))
    spec = importlib.util.spec_from_file_location("server_status_test", code)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, tmp)
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(tmp)
    st = mod.status_snapshot()
    need = {"version", "host", "port", "uptime", "bridge", "busy", "queue",
            "jobs", "last_job", "ctx", "role", "tools", "sync", "stats"}
    check(need.issubset(st), "状态快照包含面板要用的全部字段")
    check(st["version"] == mod.VERSION, "version 与模块常量一致")
    check({"online", "age"} <= set(st["bridge"]), "桥状态含 online / age")
    check({"auto", "trigger", "percent", "tokens"} <= set(st["ctx"]),
          "上下文状态含 auto / trigger / percent / tokens")
    check({"name", "chars"} <= set(st["role"]), "设定状态含 name / chars")
    check({"attached", "names"} <= set(st["tools"]), "工具状态含 attached / names")
    check({"messages"} <= set(st["sync"]), "同步状态含 messages")
    check({"requests", "errors", "compactions"} <= set(st["stats"]),
          "统计含 requests / errors / compactions")
    json.dumps(st, ensure_ascii=False)          # 必须可 JSON 序列化
    check(True, "状态快照可 JSON 序列化")


def test_log_env(tmp):
    print("5. 日志路径/上限可通过环境变量配置")
    path = os.path.join(tmp, "custom.jsonl")
    env = dict(os.environ, DS_LOG_FILE=path,
               DS_LOG_MAX_BYTES="12345", DS_LOG_MEMORY="77")
    code = ("import dslog; print(dslog.event_path()); "
            "print(dslog.MAX_BYTES); print(dslog.MAX_MEMORY)")
    out = subprocess.check_output([sys.executable, "-c", code],
                                  cwd=HERE, env=env).decode().split()
    check(out[0] == path, "DS_LOG_FILE 改变日志路径")
    check(out[1] == "12345" and out[2] == "77", "DS_LOG_MAX_BYTES / DS_LOG_MEMORY 生效")


def test_doctor(tmp):
    print("6. doctor.py 环境自检")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.run(
        [sys.executable, "doctor.py", "--port", str(port)],
        cwd=HERE, capture_output=True, text=True, timeout=30)
    check(proc.returncode == 0, f"自检退出码 0（{proc.returncode}）")
    check("自检" in proc.stdout and "✗" not in proc.stdout, "输出正常且无失败项")


def main():
    tmp = tempfile.mkdtemp(prefix="panel_test_")
    try:
        dslog = load_dslog()
        test_records_and_filters(dslog, tmp)
        test_tailer(dslog, tmp)
        test_clear(dslog, tmp)
        test_status_snapshot(tmp)
        test_log_env(tmp)
        test_doctor(tmp)
        print("\n全部通过")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
