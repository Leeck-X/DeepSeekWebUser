#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""记忆管理自测：滑动窗口 + 摘要压缩 + 上下文硬护栏。

不需要真实 API（压缩器用假的）；覆盖：
  1. token 估算
  2. 超预算触发压缩：折叠进摘要、窗口变小、摘要持久化
  3. _build_messages：系统里含摘要、窗口按预算装填、成对保留、总预算受控
  4. 压缩器失败 → 硬裁兜底不崩
  5. 重启后摘要仍在（断电恢复）
"""

import os
import shutil
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as botmod        # noqa: E402
import llm as llmmod        # noqa: E402
import onebot as obmod      # noqa: E402
from statedb import StateDB   # noqa: E402

PASS, FAIL = 0, []


def check(cond, msg):
    global PASS
    if cond:
        PASS += 1
        print(f"  ✓ {msg}")
    else:
        FAIL.append(msg)
        print(f"  ✗ {msg}")


def fake_msg(text="你好", uid=12345, group=True):
    raw = {"post_type": "message",
           "message_type": "group" if group else "private",
           "self_id": 10000, "message_id": 1, "user_id": uid,
           "group_id": 777 if group else None,
           "sender": {"nickname": "小明", "card": "", "role": "member"},
           "message": text}
    m = obmod.Msg(raw, set())
    m.text = text
    return m


def main():
    tmp = tempfile.mkdtemp(prefix="qqmem_")
    logs = []
    try:
        print("场景 1：token 估算")
        t1 = llmmod.est_tokens("你好世界")          # 4 CJK
        t2 = llmmod.est_tokens("hello world")       # 11 ascii
        check(2.7 <= t1 <= 3.0, f"4 个汉字约 2.8（实际 {t1:.2f}）")
        check(2.5 <= t2 <= 3.5, f"11 个字母约 3.1（实际 {t2:.2f}）")

        print("场景 2：超预算触发压缩 + 摘要持久 + 重启恢复")
        compact_calls = []

        def fake_compactor(old, convo):
            compact_calls.append((old, convo))
            return f"【摘要】大家和小明聊了天（{len(convo)}字记录）"

        cfg = {"db_path": os.path.join(tmp, "s.db"),
               "history_path": os.path.join(tmp, "h.db"),
               "ws_host": "127.0.0.1", "ws_port": 18100,
               "history_tokens": 900,          # 故意很小，立刻超
               "max_context_tokens": 5000,
               "summary_max_chars": 200,
               "history_rounds": 24,
               "prompt_file": os.path.join(tmp, "no.txt")}
        b = botmod.Bot(cfg, llm_call=lambda *a: "",
                       compactor=fake_compactor, log=logs.append)
        scope = "scene:g:777"
        filler = "这是一段比较长的剧情填充文本，" + "字" * 40
        for i in range(40):                    # 20 对 user/assistant
            b.history.append(scope, "user", "小明", f"{i} {filler}")
            b.history.append(scope, "assistant", "", f"回 {i}")
        b._maybe_compact(scope)
        check(len(compact_calls) == 1, "压缩器被调用一次")
        check(compact_calls[0][0] is None, "首次压缩没有旧摘要")
        summary, cov = b.history.summary(scope)
        check(summary and summary.startswith("【摘要】"), "摘要已落盘")
        rows = b.history.rows(scope)
        check(len(rows) < 80, f"折叠后只剩窗口（实际 {len(rows)} 行）")
        check(all(r[0] > cov for r in rows), "窗口行号都在摘要覆盖点之后")

        # 继续超 → 再次压缩，旧摘要合并
        for i in range(40):
            b.history.append(scope, "user", "小明", f"x{i} {filler}")
            b.history.append(scope, "assistant", "", f"回x {i}")
        b._maybe_compact(scope)
        check(len(compact_calls) == 2 and compact_calls[1][0] == summary,
              "第二次压缩把旧摘要传了进去（合并更新）")

        print("场景 3：_build_messages 窗口与护栏")
        m = fake_msg("今天怎么样")
        b.history.append(scope, "user", "小明", "今天怎么样")
        msgs = b._build_messages(m)
        sys_text = msgs[0]["content"]
        check("情节摘要" in sys_text, "system 包含情节摘要块")
        hist = msgs[1:]
        check(hist and hist[0]["role"] == "user", "窗口第一条是 user（成对保留）")
        check(hist[-1]["content"].endswith("今天怎么样"), "当前消息在窗口末尾")
        total = sum(llmmod.est_tokens(x["content"]) for x in msgs)
        check(total <= 5000, f"总 token 在护栏内（实际 {total:.0f}）")
        check(len(hist) <= 48, f"窗口行数受轮数上限约束（实际 {len(hist)}）")

        print("场景 4：压缩器失败 → 硬裁兜底")
        def bad_compactor(old, convo):
            raise RuntimeError("API 挂了")

        b2 = botmod.Bot({**cfg, "ws_port": 18101,
                         "history_path": os.path.join(tmp, "h.db"),
                         "db_path": os.path.join(tmp, "s.db")},
                        llm_call=lambda *a: "", compactor=bad_compactor,
                        log=logs.append)
        for i in range(40):                    # 先补足量，逼到触发线以上
            b2.history.append(scope, "user", "小明", f"y{i} {filler}")
            b2.history.append(scope, "assistant", "", f"回y {i}")
        before = len(b2.history.rows(scope))
        b2._maybe_compact(scope)
        after = len(b2.history.rows(scope))
        check(after < before, f"失败兜底硬裁（{before}→{after} 行）")
        check(any("硬裁" in x for x in logs), "失败写入了 WARN 日志")

        print("场景 5：重启后摘要与历史仍在")
        b3 = botmod.Bot({**cfg, "ws_port": 18102,
                         "history_path": os.path.join(tmp, "h.db"),
                         "db_path": os.path.join(tmp, "s.db")},
                        llm_call=lambda *a: "", compactor=fake_compactor,
                        log=logs.append)
        s2, cov2 = b3.history.summary(scope)
        check(s2 and s2.startswith("【摘要】"), "重启后摘要仍在")
        check(len(b3.history.rows(scope)) == after, "重启后历史行数一致")
        msgs3 = b3._build_messages(fake_msg("在吗"))
        check("情节摘要" in msgs3[0]["content"], "重启后仍把摘要注入 system")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n共 {PASS} 条断言，失败 {len(FAIL)} 条")
    if FAIL:
        for x in FAIL:
            print("  失败:", x)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
