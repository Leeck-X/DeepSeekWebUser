#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端到端自测：真 WS 服务端 + 假 OneBot 客户端 + 假 LLM。

不需要真实 QQ / NapCat / API Key：
  - 假 OneBot 实现连我们的反向 WS，发事件 JSON，收动作并回执
  - 假 LLM 替官方 API：自己调状态工具（笔记本），返回固定台词
覆盖：@机器人才回、管理员判定、私聊、工具落库、快照注入、历史、
      未 @ 群消息不消耗 LLM。
"""

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as botmod        # noqa: E402
import ws as wsmod          # noqa: E402

PASS, FAIL = 0, []


def check(cond, msg):
    global PASS
    if cond:
        PASS += 1
        print(f"  ✓ {msg}")
    else:
        FAIL.append(msg)
        print(f"  ✗ {msg}")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main():
    tmp = tempfile.mkdtemp(prefix="qqbot_")
    port = free_port()
    logs = []
    sys_prompts = []
    step = [0]

    def fake_llm(messages, tools, runner):
        """假官方 API：第一步现场发明并写下状态；第二步检查快照注入。"""
        sys_prompts.append(messages[0]["content"])
        step[0] += 1
        if step[0] == 1:
            r1 = runner("set_state", {"scope": "user", "key": "好感度",
                                      "value": 55, "min": 0, "max": 100})
            r2 = runner("set_state", {"scope": "global", "key": "镇静剂效果",
                                      "value": 80, "decay_per_hour": 5,
                                      "max": 100, "note": "午饭后吃的"})
            r3 = runner("set_state", {"scope": "scene", "key": "姿势",
                                      "value": "靠着椅背坐着",
                                      "idle_reset_hours": 24})
            check(r1.get("value") == 55 and abs(r2.get("value", 0) - 80) < 0.5
                  and r3.get("ok"), "AI 自主发明的键全部写入（user/global/scene 三级）")
            return "嗯……记住了。"
        # 第二步（管理员私聊）：核对快照注入与范围语义
        sys = sys_prompts[-1]
        check("镇静剂效果" in sys, "私聊快照包含 global 状态（跨对话生效）")
        check("靠着椅背" not in sys, "私聊快照不含群场景状态（scene 相互隔离）")
        check("管理员" in sys and "私聊" in sys, "上下文含身份与场景标注")
        v = runner("get_state", {"scope": "global", "key": "镇静剂效果"})
        check(70 <= v.get("value", 0) <= 80, "get_state 现算衰减值（约 75-80）")
        v2 = runner("get_state", {"scope": "user", "key": "好感度",
                                  "target_user_id": 12345})
        check(v2.get("value") == 55, "get_state 可用 target_user_id 查他人")
        ls = runner("list_states", {"scope": "user", "target_user_id": 12345})
        check(ls.get("states", {}).get("好感度") == 55,
              "list_states 可翻看非当前注入的范围")
        runner("adjust_state", {"scope": "user", "key": "好感度", "delta": 5,
                                "target_user_id": 12345})
        return "……（打了个哈欠）"

    cfg = {"db_path": os.path.join(tmp, "states.db"),
           "history_path": os.path.join(tmp, "history.db"),
           "ws_host": "127.0.0.1", "ws_port": port,
           "admins": [999], "group_at_only": True,
           "prompt_file": os.path.join(tmp, "no_prompt.txt")}
    try:
        b = botmod.Bot(cfg, llm_call=fake_llm, log=logs.append)
        b.onebot.start()

        # ---- 假 OneBot 实现：连入、发事件、收动作并回执 ----
        cli = wsmod.client_handshake("127.0.0.1", port)
        actions = []

        def client_loop():
            while True:
                t = cli.recv_text()
                if t is None:
                    break
                d = json.loads(t)
                actions.append(d)
                cli.send_text(json.dumps(
                    {"echo": d.get("echo"), "status": "ok",
                     "retcode": 0, "data": {"message_id": 1}},
                    ensure_ascii=False))

        threading.Thread(target=client_loop, daemon=True).start()

        def wait_actions(n, timeout=8.0):
            t0 = time.time()
            while len(actions) < n and time.time() - t0 < timeout:
                time.sleep(0.05)
            return len(actions) >= n

        # ---- 1. 群消息（@机器人）→ 工具落库 + 引用回复 ----
        ev = {"post_type": "message", "message_type": "group", "self_id": 10000,
              "message_id": 111, "user_id": 12345, "group_id": 777,
              "sender": {"nickname": "小明", "card": "", "role": "member"},
              "message": [{"type": "at", "data": {"qq": 10000}},
                          {"type": "text", "data": {"text": " 你吃过药了吗"}}]}
        cli.send_text(json.dumps(ev, ensure_ascii=False))
        check(wait_actions(1), "收到群聊回复动作")
        a = actions[0]
        check(a.get("action") == "send_group_msg"
              and a["params"]["group_id"] == 777, "动作是 send_group_msg(777)")
        segs = a["params"]["message"]
        check(segs[0]["type"] == "reply" and segs[0]["data"]["id"] == 111,
              "回复带引用原消息")
        check(segs[1]["data"]["text"] == "嗯……记住了。", "回复文本正确")
        f = b.db.get("user:12345", "好感度")
        check(f is not None and f.value == 55, "好感度落在 user:12345 范围")
        check(b.db.get("scene:g:777", "姿势") is not None, "姿势落在群 777 场景")
        check(b.db.get("global", "镇静剂效果") is not None, "药效落在 global")
        check(step[0] == 1, "未 @ 的路径尚未消耗 LLM")

        # ---- 2. 群消息（未 @）→ 不回也不耗 LLM ----
        ev2 = dict(ev, message_id=112,
                   message=[{"type": "text", "data": {"text": "没人理我"}}])
        cli.send_text(json.dumps(ev2, ensure_ascii=False))
        time.sleep(0.6)
        check(len(actions) == 1 and step[0] == 1, "未 @ 群消息：不回复、不调 LLM")

        # ---- 3. 管理员私聊 → 快照注入 + 现算衰减 + adjust ----
        ev3 = {"post_type": "message", "message_type": "private", "self_id": 10000,
               "message_id": 113, "user_id": 999,
               "sender": {"nickname": "管理员", "card": "", "role": "admin"},
               "message": "早点休息呀"}
        cli.send_text(json.dumps(ev3, ensure_ascii=False))
        check(wait_actions(2), "收到私聊回复动作")
        a2 = actions[1]
        check(a2.get("action") == "send_private_msg"
              and a2["params"]["user_id"] == 999, "动作是 send_private_msg(999)")
        check(a2["params"]["message"][0]["data"]["id"] == 113, "私聊回复带引用")
        check(a2["params"]["message"][1]["data"]["text"] == "……（打了个哈欠）",
              "私聊回复文本正确")
        check(b.db.get("user:12345", "好感度").value == 60, "adjust +5 生效")
        hrows = b.history.rows("scene:u:999")
        check(len(hrows) == 2 and hrows[1][3] == "……（打了个哈欠）",
              "私聊历史两轮已落盘")

        cli.close()
        b.onebot.stop()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n共 {PASS} 条断言，失败 {len(FAIL)} 条")
    if FAIL:
        for m in FAIL:
            print("  失败:", m)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
