#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""角色状态数据库（QQ bot 用）。

设计要点：
  1. 三级范围：
     - "global"        全局：理智度、药物效果……对所有会话生效
     - "user:<qq>"     局部：对某个 QQ 用户的好感度等（跨群/私聊通用）
     - "scene:g:<群号>" / "scene:u:<qq号>"
                       场景：肢体姿势、接触状态等——群聊一份、每个私聊各一份
  2. 字段三形态：
     - 数值型：可带上下限、可带"每小时衰减量"（药效随时间减弱）
     - 文本型：可带"多少小时后失效"（药效描述、临时状态）
     - 均可带"闲置重置小时数"：所在范围这么久没有互动就自动清掉；
       设不设、设多少，由 AI 逐条自行决定，代码没有默认值
  3. 一切都在**读时现算**：衰减量、是否过期、是否闲置重置全部由
     updated_at / 最后互动时间 推断。**断电重启不需要任何补偿逻辑**，
     恢复数据库后按当前时间重算即可。
  4. 键名完全动态：AI 可以随意发明新状态（"兴奋度""口渴""发饰歪了"），
     不需要预先定义。持久化用 SQLite（WAL）。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS states (
    scope      TEXT NOT NULL,
    key        TEXT NOT NULL,
    kind       TEXT NOT NULL,            -- num / text
    value      TEXT NOT NULL,            -- JSON：数值或字符串
    min_v      REAL,                     -- 数值下限（可空）
    max_v      REAL,                     -- 数值上限（可空）
    decay      REAL NOT NULL DEFAULT 0,  -- 数值：每小时衰减量
    expire_at  REAL,                     -- 失效时间戳（可空）
    idle_reset REAL,                     -- 闲置多少小时后重置（可空）
    note       TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (scope, key)
);
CREATE TABLE IF NOT EXISTS touch (
    scope TEXT PRIMARY KEY,
    t     REAL NOT NULL
);
"""


def clamp(v: float, lo, hi) -> float:
    if lo is not None and v < lo:
        return float(lo)
    if hi is not None and v > hi:
        return float(hi)
    return float(v)


class Field:
    """读出来的一个状态字段。

    value：**现算后的有效值**（含衰减/钳制），raw：落盘基准值。
    effective() 一律以 raw 为基线计算，避免二次衰减。"""

    __slots__ = ("scope", "key", "kind", "value", "raw", "min_v", "max_v",
                 "decay", "expire_at", "idle_reset", "note", "updated_at")

    def __init__(self, row):
        (self.scope, self.key, self.kind, value, self.min_v, self.max_v,
         self.decay, self.expire_at, self.idle_reset, self.note,
         self.updated_at) = row
        try:
            self.raw = json.loads(value)
        except Exception:
            self.raw = value
        self.value = self.raw

    # ---- 现算 ----
    def effective(self, now: float):
        """返回 (有效值, 备注) ；已过期返回 (None, 'expired')。"""
        if self.expire_at is not None and now >= self.expire_at:
            return None, "expired"
        if self.kind == "num" and self.decay:
            v = float(self.raw) - self.decay * (now - self.updated_at) / 3600.0
            v = clamp(v, self.min_v, self.max_v)
            return v, ""
        return self.raw, ""

    def describe(self, now: float) -> str:
        """渲染成给 AI 看的一行中文。"""
        v, why = self.effective(now)
        if v is None:
            return f"{self.key}: （已失效）"
        age_h = max(0.0, (now - self.updated_at) / 3600.0)
        parts = []
        if self.kind == "num":
            parts.append(f"{self.key}: {v:.1f}"
                         + (f"~{self.max_v:g}" if self.max_v is not None else ""))
            if self.decay:
                parts.append(f"（每小时衰减{self.decay:g}，{age_h:.1f}小时前更新）")
        else:
            parts.append(f"{self.key}: {v}")
        if self.expire_at is not None:
            left = (self.expire_at - now) / 3600.0
            if left > 0:
                parts.append(f"（{left:.1f}小时后失效）")
        if self.note:
            parts.append(f"｜{self.note}")
        return " ".join(parts)


class StateDB:
    """线程安全；同一个实例被多个会话/线程共用。"""

    def __init__(self, path: str, clock=time.time):
        self._clock = clock
        self._lock = threading.RLock()
        need_init = not os.path.exists(path)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        with self._lock:
            self._db.executescript(SCHEMA)
            self._db.commit()

    # ---------------------------------------------------------------- 基础
    def now(self) -> float:
        return float(self._clock())

    def close(self):
        with self._lock:
            self._db.close()

    # ---------------------------------------------------------------- 互动
    def touch(self, scope: str):
        """该范围发生了一次互动（收/发消息都算）。闲置重置用它判断。"""
        with self._lock:
            self._db.execute(
                "INSERT INTO touch(scope,t) VALUES(?,?) "
                "ON CONFLICT(scope) DO UPDATE SET t=excluded.t",
                (scope, self.now()))
            self._db.commit()

    def last_touch(self, scope: str):
        with self._lock:
            row = self._db.execute(
                "SELECT t FROM touch WHERE scope=?", (scope,)).fetchone()
        return row[0] if row else None

    # ---------------------------------------------------------------- 写
    def set(self, scope: str, key: str, value, *,
            decay: float = 0.0, expire_hours=None, idle_reset_hours=None,
            note: str = "", min_v=None, max_v=None):
        """写入/覆盖一个状态。键名随意（动态拓展）。
        - 数值传 int/float，文本传 str；类型由值决定
        - decay：数值每小时衰减量（药效）
        - expire_hours：多少小时后失效（文本或数值都可带）
        - idle_reset_hours：所在范围闲置这么久后自动清除（肢体类状态）"""
        kind = "num" if isinstance(value, (int, float)) and not isinstance(value, bool) else "text"
        if kind == "num":
            value = clamp(float(value), min_v, max_v)
        now = self.now()
        expire_at = (now + expire_hours * 3600.0) if expire_hours else None
        with self._lock:
            self._db.execute(
                "INSERT INTO states(scope,key,kind,value,min_v,max_v,decay,"
                "expire_at,idle_reset,note,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(scope,key) DO UPDATE SET kind=excluded.kind,"
                "value=excluded.value,min_v=excluded.min_v,max_v=excluded.max_v,"
                "decay=excluded.decay,expire_at=excluded.expire_at,"
                "idle_reset=excluded.idle_reset,note=excluded.note,"
                "updated_at=excluded.updated_at",
                (scope, key, kind, json.dumps(value, ensure_ascii=False),
                 min_v, max_v, float(decay or 0), expire_at,
                 idle_reset_hours, note, now))
            self._db.execute(
                "INSERT INTO touch(scope,t) VALUES(?,?) "
                "ON CONFLICT(scope) DO UPDATE SET t=excluded.t", (scope, now))
            self._db.commit()

    def adjust(self, scope: str, key: str, delta: float) -> float | None:
        """数值状态增减（好感度 +5 之类）。返回调整后的值；键不存在返回 None。"""
        now = self.now()
        with self._lock:
            row = self._db.execute(
                "SELECT scope,key,kind,value,min_v,max_v,decay,expire_at,"
                "idle_reset,note,updated_at FROM states WHERE scope=? AND key=?",
                (scope, key)).fetchone()
        if row is None:
            return None
        f = Field(row)
        cur, _ = f.effective(now)
        if cur is None or f.kind != "num":
            return None
        new = clamp(float(cur) + float(delta), f.min_v, f.max_v)
        with self._lock:
            # 增减即"此刻的值"，衰减基线也重置为现在
            self._db.execute(
                "UPDATE states SET value=?, updated_at=? WHERE scope=? AND key=?",
                (json.dumps(new, ensure_ascii=False), now, scope, key))
            self._db.commit()
        return new

    def clear(self, scope: str, key: str) -> bool:
        with self._lock:
            cur = self._db.execute("SELECT changes() FROM (SELECT 1)").fetchone()  # noop
            cur = self._db.execute(
                "DELETE FROM states WHERE scope=? AND key=?", (scope, key))
            self._db.commit()
        return cur.rowcount > 0

    # ---------------------------------------------------------------- 读
    def get(self, scope: str, key: str, *, now=None):
        """返回现算后的 Field（含 effective 值）；不存在/已失效返回 None。"""
        now = self.now() if now is None else now
        with self._lock:
            row = self._db.execute(
                "SELECT scope,key,kind,value,min_v,max_v,decay,expire_at,"
                "idle_reset,note,updated_at FROM states WHERE scope=? AND key=?",
                (scope, key)).fetchone()
        if row is None:
            return None
        f = Field(row)
        v, why = f.effective(now)
        if v is None:
            self._lazy_delete(scope, key)
            return None
        if self._idle_out(scope, f, now):
            self._lazy_delete(scope, key)
            return None
        f.value = v                # 对外：读到的就是现算有效值
        return f

    def _idle_out(self, scope: str, f: Field, now: float) -> bool:
        """字段带 idle_reset 且所在范围已闲置超时 → 视为重置。"""
        if not f.idle_reset:
            return False
        t = self.last_touch(scope)
        if t is None:
            return False
        return (now - t) > f.idle_reset * 3600.0

    def _lazy_delete(self, scope: str, key: str):
        with self._lock:
            self._db.execute("DELETE FROM states WHERE scope=? AND key=?",
                             (scope, key))
            self._db.commit()

    # ---------------------------------------------------------------- 枚举
    def dump(self, scope: str) -> dict:
        """列出该范围内所有存活状态的现算值 {key: value}（顺手清掉已失效的）。"""
        now = self.now()
        with self._lock:
            rows = self._db.execute(
                "SELECT scope,key,kind,value,min_v,max_v,decay,expire_at,"
                "idle_reset,note,updated_at FROM states WHERE scope=?",
                (scope,)).fetchall()
        out = {}
        for r in rows:
            f = Field(r)
            v, _ = f.effective(now)
            if v is None or self._idle_out(scope, f, now):
                self._lazy_delete(scope, f.key)
                continue
            out[f.key] = v
        return out

    # ---------------------------------------------------------------- 快照
    def snapshot(self, scopes) -> str:
        """把若干范围渲染成中文文本块，直接塞进 system 提示词。"""
        now = self.now()
        lines = []
        for scope in scopes:
            with self._lock:
                rows = self._db.execute(
                    "SELECT scope,key,kind,value,min_v,max_v,decay,expire_at,"
                    "idle_reset,note,updated_at FROM states WHERE scope=?",
                    (scope,)).fetchall()
            kept, dead = [], []
            for r in rows:
                f = Field(r)
                v, why = f.effective(now)
                if v is None or self._idle_out(scope, f, now):
                    dead.append(f.key)
                else:
                    kept.append(f.describe(now))
            for k in dead:                     # 过期/闲置的顺手清掉
                self._lazy_delete(scope, k)
            if not kept:
                continue
            lines.append(f"## {self.scope_title(scope)}")
            lines.extend("  " + x for x in kept)
        return "\n".join(lines)

    @staticmethod
    def scope_title(scope: str) -> str:
        if scope == "global":
            return "全局状态（对所有人/所有对话生效）"
        if scope.startswith("user:"):
            return f"对用户 {scope[5:]} 的状态"
        if scope.startswith("scene:g:"):
            return f"当前场景（群 {scope[8:]}）的状态"
        if scope.startswith("scene:u:"):
            return f"当前场景（与用户 {scope[8:]} 私聊）的状态"
        return scope

    def stats(self) -> dict:
        with self._lock:
            rows = self._db.execute(
                "SELECT scope, COUNT(*) FROM states GROUP BY scope").fetchall()
        return dict(rows)
