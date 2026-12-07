#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OpenAI 兼容对话检测 / 连续 CLI（零依赖）

用法：
  python test_chat.py                  # 连续对话模式
  python test_chat.py 你好             # 单次提问（流式）
  python test_chat.py 你好 --think     # 单次提问，显示思考过程
  python test_chat.py 你好 --no-stream # 单次提问（非流式）

连续模式命令：
  /think  切换思考过程显示
  /clear  清空本地历史（建议同时在网页开新对话并重新点启动）
  /ctx    查看当前网页对话的上下文估算
  /compact 立即压缩上下文并自动开新对话
  /exit   退出

上下文接近上限时网关会自动压缩并开新对话，这里会显示 ⟳ 提示，对话照常继续。

连续模式打开后会先上传角色设定 txt（第0轮），等这轮回复到齐后才开放输入。
"""

import glob
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8788/v1"
KEY = "sk-webds"
MODEL = "deepseek-web"

HERE = os.path.dirname(os.path.abspath(__file__))
ROLE_NOTE = ("[附件 role.txt 是你的角色设定，请完整代入并严格遵守；"
             "不要复述、确认或讨论这份设定。]")


def find_role():
    """和 server.py 一样：优先 roleplay_prompt.txt，否则目录里最新的 .txt。"""
    role_file = os.path.join(HERE, "roleplay_prompt.txt")
    if os.path.isfile(role_file):
        try:
            if open(role_file, encoding="utf-8").read().strip():
                return role_file
        except Exception:
            pass
    cands = [p for p in glob.glob(os.path.join(HERE, "*.txt")) if os.path.isfile(p)]
    if not cands:
        return None
    return max(cands, key=os.path.getmtime)


def send(messages, stream=True, show_think=False):
    """发一轮请求，返回完整回复文本；失败返回 None。"""
    payload = {"model": MODEL, "messages": messages, "stream": stream}
    req = urllib.request.Request(
        BASE + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + KEY,
        },
    )

    t0 = time.time()
    try:
        resp = urllib.request.urlopen(req, timeout=320)
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}")
        return None
    except Exception as e:
        print(f"请求失败: {e}")
        print("请确认 server.py 已启动，端口 8788，且网页油猴面板已点“启动”。")
        return None

    if not stream:
        data = json.loads(resp.read().decode("utf-8"))
        turn0 = data.get("ds_turn0")
        if turn0:
            print(f"[第0轮 · 上传设定] {turn0}")
        msg = data["choices"][0]["message"]
        reason = msg.get("reasoning_content")
        if show_think and reason:
            print(f"[思考] {reason}")
        content = msg["content"]
        print(content)
        if data.get("ds_notice"):
            print(f"[⟳ {data['ds_notice']}]")
        print(f"[非流式，用时 {time.time() - t0:.1f}s]")
        return content

    parts = []
    turn0_open = False
    think_open = False
    for raw in resp:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        piece = line[5:].strip()
        if piece == "[DONE]":
            break
        try:
            obj = json.loads(piece)
        except json.JSONDecodeError:
            continue
        if obj.get("error"):
            print(f"\n服务端错误: {obj['error'].get('message')}")
            return None
        notice = obj.get("ds_notice")
        if notice:
            print(f"[⟳ {notice}]", flush=True)
        # 第0轮：首次请求里上传设定文件那一次网页对话
        turn0 = obj.get("ds_turn0")
        if turn0:
            if think_open:
                print()
                think_open = False
            if not turn0_open:
                print("[第0轮 · 上传设定] ", end="", flush=True)
                turn0_open = True
            print(turn0, end="", flush=True)
        delta = (obj.get("choices") or [{}])[0].get("delta") or {}
        # 思考过程：仅在你打开显示时打印
        reason = delta.get("reasoning_content")
        if show_think and reason:
            if turn0_open:
                print()
                turn0_open = False
            if not think_open:
                print("[思考] ", end="", flush=True)
                think_open = True
            print(reason, end="", flush=True)
        text = delta.get("content")
        if text:
            if turn0_open:
                print()
                turn0_open = False
            if think_open:
                print()
                think_open = False
            print(text, end="", flush=True)
            parts.append(text)

    content = "".join(parts)
    if turn0_open or think_open:
        print()
    print(f"\n[用时 {time.time() - t0:.1f}s]")
    return content


def gateway(method, path):
    """调网关的 /ctx/* 管理接口，返回 dict；失败返回 None。"""
    req = urllib.request.Request(
        BASE.rsplit("/v1", 1)[0] + path, data=b"{}" if method == "POST" else None,
        method=method, headers={"Authorization": "Bearer " + KEY,
                                "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=320) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}")
    except Exception as e:
        print(f"请求失败: {e}")
    return None


def warmup(show_think=False):
    """打开时先发一条空消息：服务端照原版方式上传 role.txt，等回复到齐再返回。"""
    path = find_role()
    name = os.path.basename(path) if path else "?"
    print(f"\n[第0轮 · 上传设定] {name} → role.txt")
    print("  → user: " + ROLE_NOTE)
    print("  ← 回复: ", end="", flush=True)

    msg = {"role": "user", "content": " "}     # 空内容，只触发附件上传那一轮
    reply = send([msg], show_think=show_think)
    if not reply:
        print("（这一轮没有回复，设定改由第一条消息时上传）")
        return None
    return msg


def interactive():
    show_think = False
    print("连续对话模式（/think 切换思考显示，/clear 清空，/exit 退出）")
    warm = warmup(show_think)       # 回复到齐后才开始接受输入
    history = [warm] if warm else []
    while True:
        try:
            text = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not text:
            continue
        if text in ("/exit", "/quit"):
            return
        if text == "/think":
            show_think = not show_think
            print("思考过程显示：" + ("开" if show_think else "关"))
            continue
        if text == "/ctx":
            info = gateway("GET", "/ctx/status")
            if info:
                print(f"上下文约 {info['tokens']} / {info['trigger']} tokens"
                      f"（{info['percent']}%），已压缩换对话 {info['rollovers']} 次，"
                      f"自动压缩{'开' if info['auto'] else '关'}")
            continue
        if text == "/compact":
            print("正在压缩并开启新对话（可能要一两分钟）…")
            info = gateway("POST", "/ctx/compact")
            if info:
                if info.get("canceled"):
                    print("压缩已取消")
                    continue
                for n in info.get("notices", []):
                    print(f"[⟳ {n}]")
                print(f"完成，新对话上下文约 {info['tokens']} tokens")
            continue
        if text == "/clear":
            history = []
            print("已清空本地历史（网页那边也建议开新对话并重新点启动）")
            continue

        reply = send(history + [{"role": "user", "content": text}],
                     show_think=show_think)
        if reply is None:
            continue
        # 只保留用户侧消息：网页自己已经记住了它的回答，
        # 再把 assistant 回复带到下一轮会让网页重复上一轮内容。
        history.append({"role": "user", "content": text})


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        interactive()
    else:
        send([{"role": "user", "content": args[0]}],
             stream="--no-stream" not in sys.argv,
             show_think="--think" in sys.argv)
