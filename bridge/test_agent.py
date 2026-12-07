#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
agent.py 的离线自测：命令解析、多行 write 块、edit（SEARCH/REPLACE）、网关重试。
不需要网关、浏览器，也不会动你的工作目录（全部在临时目录里）。

用法：python test_agent.py
"""

import os
import shutil
import tempfile

import agent

FAILED = []


def check(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg)
    if not cond:
        FAILED.append(msg)


def rd(path, mode="r"):
    with open(path, mode, **({} if "b" in mode else {"encoding": "utf-8"})) as f:
        return f.read()


def edit_cmd(path, search, replace):
    return agent.Block(path, f"<<<<<<< SEARCH\n{search}\n=======\n{replace}\n>>>>>>> REPLACE")


def main():
    wd = tempfile.mkdtemp(prefix="agent_test_")
    try:
        print("解析：单行命令")
        c = agent.parse_commands(">> list .")
        check(c == [("list", ".")], "list 解析正确")
        c = agent.parse_commands("done 全部完成")
        check(c == [("done", "全部完成")], "漏写 >> 的 done 也能识别")

        print("解析：write 多行块")
        reply = ('>> write a.py <<EOF\nprint("a\\nb")\n>> not_a_command x\nx = 1\nEOF\n'
                 '>> run echo hi')
        c = agent.parse_commands(reply)
        check(len(c) == 2 and c[0][0] == "write" and c[1] == ("run", "echo hi"),
              "块结束后的命令被识别，共 2 条")
        blk = c[0][1]
        check(isinstance(blk, agent.Block) and blk.path == "a.py", "块的路径正确")
        check('print("a\\nb")' in blk.body and ">> not_a_command x" in blk.body,
              "块里的 \\n 字面量和 >> 开头的行都原样保留，没有被当成命令")

        c = agent.parse_commands('>> write b.txt <<EOF\n第一行\n第二行')
        check(len(c) == 1 and c[0][1].body == "第一行\n第二行\n", "漏写结束符时取到回复末尾")
        c = agent.parse_commands(">> write c.txt <<'EOF'\nhi\nEOF")
        check(c[0][1].path == "c.txt" and c[0][1].body == "hi\n", "<<'EOF' 带引号的写法也行")
        c = agent.parse_commands(">> write x.txt :: a\\nb")
        check(c == [("write", "x.txt :: a\\nb")], "旧的单行 :: 写法解析不受影响")

        print("write：块 / 旧写法")
        r = agent.tool_write(agent.Block("sub/m.py", 's = "a\\nb"\n'), wd)
        check(rd(os.path.join(wd, "sub", "m.py")) == 's = "a\\nb"\n',
              "块形式写入原样保留 \\n 字面量，且自动建目录")
        agent.tool_write("t.txt :: 1\\n2", wd)
        check(rd(os.path.join(wd, "t.txt")) == "1\n2", "旧写法仍把 \\n 转成换行")

        print("edit：SEARCH/REPLACE")
        path = os.path.join(wd, "app.py")
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write('import sys\n\ndef main():\n    print("hi")\n    return 0\n')
        r = agent.tool_edit(edit_cmd("app.py", '    print("hi")', '    print("hello")'), wd)
        check("已修改" in r and 'print("hello")' in rd(path) and "return 0" in rd(path),
              "单块替换成功，其余内容不变")

        r = agent.tool_edit(edit_cmd("app.py", "不存在的文字", "x"), wd)
        check("没找到" in r and "readrange" in r, "找不到原文：报错并提示先 readrange")

        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("a = 1\nb = 1\n")
        r = agent.tool_edit(edit_cmd("app.py", "= 1", "= 2"), wd)
        check("2 次" in r and rd(path) == "a = 1\nb = 1\n", "出现多次：拒绝修改并要求更多上下文")

        body = ("<<<<<<< SEARCH\na = 1\n=======\na = 10\n>>>>>>> REPLACE\n"
                "<<<<<<< SEARCH\nzzz\n=======\nq\n>>>>>>> REPLACE")
        r = agent.tool_edit(agent.Block("app.py", body), wd)
        check("第 2 个块" in r and rd(path) == "a = 1\nb = 1\n",
              "多块原子性：第 2 块失败则第 1 块也不落盘")

        body = ("<<<<<<< SEARCH\na = 1\n=======\na = 10\n>>>>>>> REPLACE\n"
                "<<<<<<< SEARCH\nb = 1\n=======\n>>>>>>> REPLACE")
        r = agent.tool_edit(agent.Block("app.py", body), wd)
        check("2 处" in r and rd(path) == "a = 10\n", "多块成功；REPLACE 为空表示删除")

        crlf = os.path.join(wd, "run.bat")
        with open(crlf, "wb") as f:
            f.write(b"@echo off\r\necho old\r\npause\r\n")
        agent.tool_edit(edit_cmd("run.bat", "echo old", "echo new"), wd)
        check(rd(crlf, "rb") == b"@echo off\r\necho new\r\npause\r\n",
              "CRLF 文件改完仍是 CRLF（bat 不会被改坏）")

        gbk = os.path.join(wd, "g.txt")
        with open(gbk, "wb") as f:
            f.write("中文".encode("gbk"))
        r = agent.tool_edit(edit_cmd("g.txt", "x", "y"), wd)
        check("UTF-8" in r and rd(gbk, "rb") == "中文".encode("gbk"),
              "非 UTF-8 文件：拒绝并保持原样")

        check("文件不存在" in agent.tool_edit(edit_cmd("nope.txt", "a", "b"), wd),
              "文件不存在：提示改用 write")
        check("用法" in agent.tool_edit("app.py :: a", wd), "单行误用 edit：给出用法")
        check("没有识别到" in agent.tool_edit(agent.Block("app.py", "随便写点"), wd),
              "没有 SEARCH/REPLACE 块：给出提示")

        print("重试：只对“任务没送到网页”的错误重试")
        calls = []
        orig_once, orig_sleep = agent._chat_once, agent.time.sleep
        agent.time.sleep = lambda s: None

        def flaky(messages, args, label=""):
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError("网关返回 502：浏览器桥没有领取任务")
            return "ok"

        agent._chat_once = flaky
        try:
            check(agent.chat([], None) == "ok" and len(calls) == 3,
                  "“没有领取”：重试 2 次后成功")

            def fatal(messages, args, label=""):
                calls.append(1)
                raise RuntimeError("网关返回 502：网页超过 300 秒没有回传，已中断。")

            calls.clear()
            agent._chat_once = fatal
            try:
                agent.chat([], None)
                check(False, "应当抛错")
            except RuntimeError:
                check(len(calls) == 1, "网页中途失败：不重试（消息可能已送达，避免重复）")

            calls.clear()
            agent._chat_once = lambda *a, **k: (calls.append(1), (_ for _ in ()).throw(
                RuntimeError("浏览器桥未连接")))[1]
            try:
                agent.chat([], None)
            except RuntimeError:
                check(len(calls) == agent.RETRY_TIMES + 1, "一直不通：重试到上限后抛错")
        finally:
            agent._chat_once, agent.time.sleep = orig_once, orig_sleep
    finally:
        shutil.rmtree(wd, ignore_errors=True)

    if FAILED:
        print(f"\n失败 {len(FAILED)} 项")
        raise SystemExit(1)
    print("\n全部通过")


if __name__ == "__main__":
    main()
