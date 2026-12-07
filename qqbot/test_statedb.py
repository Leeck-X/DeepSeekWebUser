#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""statedb.py 自测：零依赖、不需要真实环境。

重点覆盖：
  1. 数值衰减读时现算（含上下限）
  2. 文本/数值的定时失效
  3. 闲置重置（肢体状态 24 小时无互动清掉；好感度不设闲置所以保留）
  4. **断电恢复**：关库 → 时间前进 → 重开库，按 updated_at 正确推断
  5. 任意键名动态拓展、adjust、快照渲染
"""

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from statedb import StateDB   # noqa: E402

PASS = 0
FAIL = []


def check(cond, msg):
    global PASS
    if cond:
        PASS += 1
        print(f"  ✓ {msg}")
    else:
        FAIL.append(msg)
        print(f"  ✗ {msg}")


class FakeClock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def fwd(self, hours):
        self.t += hours * 3600.0


def main():
    tmp = tempfile.mkdtemp(prefix="statedb_")
    db_path = os.path.join(tmp, "states.db")
    clock = FakeClock()
    try:
        db = StateDB(db_path, clock=clock)

        print("场景 1：数值上下限与 adjust")
        db.set("user:10086", "好感度", 50, min_v=0, max_v=100)
        check(db.get("user:10086", "好感度").value == 50, "初始好感度 50")
        check(db.adjust("user:10086", "好感度", 60) == 100, "+60 被上限截到 100")
        check(db.adjust("user:10086", "好感度", -999) == 0, "-999 被下限截到 0")
        db.set("user:10086", "好感度", 40)
        check(db.adjust("user:10086", "不存在键", 1) is None, "不存在的键 adjust 返回 None")
        db.set("global", "理智度", 85, min_v=0, max_v=100)
        check(db.get("global", "理智度").value == 85, "全局理智度 85")

        print("场景 2：药物衰减——读时现算，写盘值不变")
        db.set("global", "镇静剂效果", 80, min_v=0, max_v=100, decay=5,
               note="服用镇静剂后反应迟钝")
        clock.fwd(3)                                  # 3 小时过去
        f = db.get("global", "镇静剂效果")
        check(abs(f.value - 65) < 1e-9, "3 小时后 80-5*3=65（现算）")
        with db._lock:
            raw = db._db.execute(
                "SELECT value FROM states WHERE scope='global' AND key='镇静剂效果'"
            ).fetchone()
        check(json_raw_is(raw[0], 80), "落盘仍是基准值 80（衰减不写盘）")
        clock.fwd(30)                                 # 再过 30 小时
        check(db.get("global", "镇静剂效果").value == 0, "衰减到底后钳在 0")
        db.set("global", "兴奋度", 30, decay=10)
        check(db.get("global", "兴奋度").value == 30, "重写后基线重置为 30")

        print("场景 3：定时失效")
        db.set("global", "退烧药药效描述", "体温回落中，畏寒", expire_hours=8)
        clock.fwd(7.9)
        check(db.get("global", "退烧药药效描述") is not None, "7.9h 仍在")
        clock.fwd(0.2)
        check(db.get("global", "退烧药药效描述") is None, "8h 后失效并清除")

        print("场景 4：闲置重置（肢体状态 24 小时无互动清掉，好感度保留）")
        db.set("scene:g:群1", "姿势", "坐在长椅上", idle_reset_hours=24)
        db.touch("scene:g:群1")
        db.touch("scene:g:群1")                        # 又互动一次
        clock.fwd(23)
        check(db.get("scene:g:群1", "姿势") is not None, "23h 有互动仍在")
        clock.fwd(2)                                  # 距上次互动 25h
        check(db.get("scene:g:群1", "姿势") is None, "闲置超 24h 自动重置")
        check(db.get("user:10086", "好感度") is not None,
              "好感度不设闲置重置，跨闲置期保留")
        # 互动会刷新闲置窗口
        db.set("scene:g:群1", "左手", "被握住", idle_reset_hours=24)
        clock.fwd(12); db.touch("scene:g:群1"); clock.fwd(12)
        check(db.get("scene:g:群1", "左手") is not None,
              "12h 时互动过一次，再过 12h 不算闲置")

        print("场景 5：断电恢复——关库、时间前进、重开")
        db.set("global", "安眠药", 40, min_v=0, decay=4)
        db.close()
        clock.fwd(6)                                  # 断电 6 小时
        db2 = StateDB(db_path, clock=clock)
        f = db2.get("global", "安眠药")
        check(f is not None and abs(f.value - 16) < 1e-9,
              "重启后按上次更新时间推断：40-4*6=16")
        check(db2.get("scene:g:群1", "左手") is not None,
              "重启后距互动 18h 未超窗口，肢体状态仍在")
        clock.fwd(7)                                  # 距上次互动 25h
        check(db2.get("scene:g:群1", "左手") is None, "重启后闲置重置同样生效")
        check(db2.get("user:10086", "好感度") is not None, "重启后好感度保留")
        db = db2

        print("场景 6：动态键、快照渲染")
        db.set("user:10086", "发饰", "歪到左边了", note="刚才被抓乱")
        db.set("global", "口渴度", 55, min_v=0, max_v=100, decay=2)
        db.set("scene:u:10086", "情绪", "有点困")     # AI 随手发明的键也收
        snap = db.snapshot(["global", "user:10086", "scene:u:10086"])
        for piece in ("全局状态", "理智度: 85", "口渴度", "对用户 10086",
                      "好感度", "发饰", "私聊", "有点困"):
            check(piece in snap, f"快照包含「{piece}」")
        print("---- 快照样例 ----")
        print(snap)
        print("------------------")
        check(db.stats()["global"] >= 3, "统计按范围计数")

        print("场景 7：clear 与文本衰减不适用")
        db.set("global", "临时flag", "x")
        check(db.clear("global", "临时flag") is True, "clear 删除存在的键")
        check(db.clear("global", "临时flag") is False, "再 clear 返回 False")
        check(db.get("global", "口渴度").value > 0, "数值状态读取正常")

        db.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n共 {PASS} 条断言，失败 {len(FAIL)} 条")
    if FAIL:
        for m in FAIL:
            print("  失败:", m)
        sys.exit(1)
    print("全部通过")


def json_raw_is(raw, val):
    import json
    try:
        return json.loads(raw) == val
    except Exception:
        return False


if __name__ == "__main__":
    main()
