#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QQ 角色机器人主线：OneBot 事件 → 状态笔记本 + 历史 → 官方 API → 回复。

核心思想：数据库只是一个**笔记本**。
  - 代码不预置任何状态键；AI 想记什么就写什么（set_state 任意键名）
  - 三种范围只给客观语义，放哪级由 AI 自行判断：
      global  对所有人、所有对话长期生效（例：吃下的药的效果）
      user    只针对某个 QQ 号（例：对某人的态度），跨群/私聊通用
      scene   当前这场对话（一个群一份、每个私聊各一份；例：姿势、接触）
  - 数值可带"每小时衰减"与"失效时长"——**全部读时现算**，断电后按
    上次更新时间自动推断，无需补偿
  - scene 级可带 idle_reset_hours：这场对话闲置超时自动清（例：肢体状态）
  - 好感度之类的增减用 adjust_state

LLM 走官方 API（config.json / 环境变量），原生 function calling。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

import llm as llmmod
import onebot as obmod
from statedb import StateDB

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(HERE, "config.json")

DEFAULT_CONFIG = {
    "api_base": llmmod.DEFAULT_BASE,
    "model": llmmod.DEFAULT_MODEL,
    "api_key": "",
    "prompt_file": "prompt.txt",          # 角色设定（可空）
    "admins": [],
    "ws_host": "127.0.0.1",
    "ws_port": 8080,
    "db_path": "states.db",
    "history_path": "history.db",
    "history_rounds": 24,                  # 窗口内最多保留的对话轮数
    "history_tokens": 9000,                 # 历史（摘要+窗口）token 预算
    "max_context_tokens": 20000,           # 单次请求 token 硬护栏
    "summary_max_chars": 3000,             # 场景摘要长度上限
    "group_at_only": True,                 # 群里只有 @机器人 才回
    "max_input_chars": 1500,
}

# ---- 给 LLM 的工具：中性笔记本语义，不预设任何键 ----
TOOLS = [
    {"type": "function", "function": {
        "name": "set_state",
        "description": ("往笔记本里写/覆盖一条状态。键名随意、可以自由发明新状态。"
                        "数值传 number（可带 min/max 边界、每小时衰减 decay_per_hour、"
                        "expire_hours 后失效）；描述性状态传 string（可带 expire_hours）。"
                        "scene 级可带 idle_reset_hours：该对话闲置这么久后此状态自动清除。"),
        "parameters": {"type": "object", "properties": {
            "scope": {"type": "string", "enum": ["global", "user", "scene"],
                      "description": "global=对所有人生效；user=对 target_user_id（默认当前说话人）生效；scene=仅当前这场对话"},
            "key": {"type": "string", "description": "状态名（任意，例如你自己发明的）"},
            "value": {"description": "数值或文字描述"},
            "min": {"type": "number"}, "max": {"type": "number"},
            "decay_per_hour": {"type": "number", "description": "数值每小时衰减量（如药效消退）"},
            "expire_hours": {"type": "number", "description": "多少小时后自动失效"},
            "idle_reset_hours": {"type": "number", "description": "对话闲置该时长后自动清除；设不设、设多少由你决定"},
            "note": {"type": "string", "description": "备注（何时/为何记录）"},
            "target_user_id": {"type": "integer", "description": "scope=user 时的对象，默认当前说话人"},
        }, "required": ["scope", "key", "value"]}}},
    {"type": "function", "function": {
        "name": "adjust_state",
        "description": "对已有数值状态做增减（如 +5），返回新值。",
        "parameters": {"type": "object", "properties": {
            "scope": {"type": "string", "enum": ["global", "user", "scene"]},
            "key": {"type": "string"},
            "delta": {"type": "number"},
            "target_user_id": {"type": "integer"},
        }, "required": ["scope", "key", "delta"]}}},
    {"type": "function", "function": {
        "name": "get_state",
        "description": "查一条状态的当前有效值（会按时间衰减/失效现算）。",
        "parameters": {"type": "object", "properties": {
            "scope": {"type": "string", "enum": ["global", "user", "scene"]},
            "key": {"type": "string"},
            "target_user_id": {"type": "integer"},
        }, "required": ["scope", "key"]}}},
    {"type": "function", "function": {
        "name": "list_states",
        "description": "列出某个范围当前所有状态及现算值（翻看笔记本用）。当前三份快照每轮已自动注入，只有想看别的范围时才需要调它。",
        "parameters": {"type": "object", "properties": {
            "scope": {"type": "string", "enum": ["global", "user", "scene"]},
            "target_user_id": {"type": "integer"},
        }, "required": ["scope"]}}},
    {"type": "function", "function": {
        "name": "clear_state",
        "description": "从笔记本里删除一条状态。",
        "parameters": {"type": "object", "properties": {
            "scope": {"type": "string", "enum": ["global", "user", "scene"]},
            "key": {"type": "string"},
            "target_user_id": {"type": "integer"},
        }, "required": ["scope", "key"]}}},
]

NOTEBOOK_PROMPT = """\
## 状态笔记本
这是一个纯工具：容量、用法、何时使用，全部由你自行处理与规划，本说明只陈述机制。

工具：set_state（写/覆盖一条，键名随意；不存在即新建，存在即覆盖，时间参数同一调用里带上）、
adjust_state（数值增减）、get_state（查单条现算值）、list_states（翻看整个范围）、
clear_state（删除）。

范围（scope）：
- global：对所有对话生效
- user：针对某个 QQ 号（不传 target_user_id 默认当前说话人）
- scene：仅当前这场对话

时间参数全部可选、无默认值，不设即永久保留：
- decay_per_hour：数值每小时衰减
- expire_hours：到期自动失效
- idle_reset_hours：对话闲置后自动清除

衰减/失效由系统按当前时间现算（断电后按上次更新时间推断）：你写入的是基准值，
随时间推演由系统负责，不需要你手动改数值。"""


class History:
    """每场对话的记忆：滑动窗口 + 情节摘要（会话摘要记忆的通行做法）。

    历史超预算时不硬丢：最老的部分交给压缩器（默认官方 API）合并成
    "情节摘要"落盘，窗口只保留最近轮次；摘要与折叠位置持久化，断电不丢。
    摘要只管剧情；数值状态在笔记本里另行现算，两套记忆互不重复。
    """

    def __init__(self, path, tokens: int, summary_max_chars: int):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS history("
                         "scope TEXT, seq INTEGER, role TEXT, name TEXT,"
                         "text TEXT, PRIMARY KEY(scope, seq))")
        self._db.execute("CREATE TABLE IF NOT EXISTS summary("
                         "scope TEXT PRIMARY KEY, seq INTEGER, text TEXT,"
                         "updated_at REAL)")
        self._db.commit()
        self._lock = threading.Lock()
        self.tokens = tokens
        self.summary_max_chars = summary_max_chars

    def append(self, scope: str, role: str, name: str, text: str):
        with self._lock:
            seq = (self._db.execute(
                "SELECT COALESCE(MAX(seq),0)+1 FROM history WHERE scope=?",
                (scope,)).fetchone()[0])
            self._db.execute("INSERT INTO history VALUES(?,?,?,?,?)",
                             (scope, seq, role, name, text[:4000]))
            # 安全阀：压缩器一直失败时防表无限膨胀（正常路径由压缩负责删旧）
            self._db.execute("DELETE FROM history WHERE scope=? AND seq<=?",
                             (scope, seq - 400))
            self._db.commit()

    def rows(self, scope: str):
        """[(seq, role, name, text)] 按时间正序。"""
        with self._lock:
            return self._db.execute(
                "SELECT seq,role,name,text FROM history WHERE scope=? "
                "ORDER BY seq", (scope,)).fetchall()

    def summary(self, scope: str):
        """返回 (摘要文本, 已覆盖到的行号)；无摘要返回 (None, 0)。"""
        with self._lock:
            row = self._db.execute(
                "SELECT seq,text FROM summary WHERE scope=?", (scope,)).fetchone()
        return (row[1], row[0]) if row else (None, 0)

    def set_summary(self, scope: str, text: str, upto_seq: int):
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO summary VALUES(?,?,?,?)",
                (scope, upto_seq, text, time.time()))
            self._db.commit()

    def fold(self, scope: str, upto_seq: int):
        """把 seq<=upto_seq 的行并入摘要后删除。"""
        with self._lock:
            self._db.execute("DELETE FROM history WHERE scope=? AND seq<=?",
                             (scope, upto_seq))
            self._db.commit()


SUMMARY_PROMPT = """\
把下面的对话记录压缩成一段连贯的情节摘要。要求：
- 第三人称、按时间顺序叙述
- 保留关键事件、每个人的重要言行、人物关系变化
- 数值类状态（各种数值、药效等）不必罗列，另有笔记本系统管理
- 不超过 {max} 字
- 有旧摘要时，把它与新的对话内容合并成一份新的摘要

旧摘要：
{old}

对话记录：
{rows}"""


class Bot:
    def __init__(self, config=None, llm_call=None, compactor=None, log=print):
        self.cfg = dict(DEFAULT_CONFIG)
        if config:
            self.cfg.update(config)
        self.log = log
        self.db = StateDB(self.path(self.cfg["db_path"]))
        self.history = History(self.path(self.cfg["history_path"]),
                                int(self.cfg["history_tokens"]),
                                int(self.cfg["summary_max_chars"]))
        self._llm_call = llm_call or (
            lambda messages, tools, runner:
                llmmod.run_agent(*llmmod.load_llm(self.cfg), messages,
                                 tools, runner))
        self._compactor = compactor or self._api_compactor
        self._role_prompt = self._load_prompt()
        self.onebot = obmod.OneBotServer(
            self.cfg["ws_host"], int(self.cfg["ws_port"]),
            self.cfg["admins"], on_message=self.on_message, logger=log)
        self._reply_lock = threading.Lock()   # 同场对话串行回复

    def path(self, p):
        return p if os.path.isabs(p) else os.path.join(HERE, p)

    def _load_prompt(self):
        f = self.path(self.cfg["prompt_file"])
        if os.path.isfile(f):
            with open(f, encoding="utf-8") as fp:
                return fp.read().strip()
        return ""

    # ---------------------------------------------------------------- 工具执行
    def _resolve_scope(self, name: str, m, args):
        tgt = args.get("target_user_id") or m.uid
        if name == "global":
            return "global"
        if name == "user":
            return f"user:{tgt}"
        return m.scene_scope

    def _run_tool(self, name: str, args: dict, m=None):
        """m 为 None（直接调用）或当前 Msg。"""
        if m is None:
            return {"error": "无消息上下文"}
        scope = self._resolve_scope(args.get("scope", "scene"), m, args)
        key = str(args.get("key", ""))
        if name != "list_states" and not key:
            return {"error": "缺少 key"}
        if name == "set_state":
            self.db.set(scope, key, args.get("value"),
                        decay=args.get("decay_per_hour") or 0,
                        expire_hours=args.get("expire_hours"),
                        idle_reset_hours=args.get("idle_reset_hours"),
                        note=str(args.get("note") or ""),
                        min_v=args.get("min"),
                        max_v=args.get("max"))
            f = self.db.get(scope, key)
            return {"ok": True, "scope": scope, "key": key,
                    "value": (f.value if f else None)}
        if name == "adjust_state":
            new = self.db.adjust(scope, key, args.get("delta") or 0)
            return ({"ok": True, "scope": scope, "key": key, "value": new}
                    if new is not None else
                    {"error": f"数值状态不存在: {scope}/{key}"})
        if name == "get_state":
            f = self.db.get(scope, key)
            return ({"scope": scope, "key": key, "value": f.value,
                     "updated_at": f.updated_at}
                    if f else {"scope": scope, "key": key, "value": None})
        if name == "list_states":
            return {"scope": scope, "states": self.db.dump(scope)}
        if name == "clear_state":
            return {"ok": self.db.clear(scope, key), "scope": scope, "key": key}
        return {"error": f"未知工具 {name}"}

    # ---------------------------------------------------------------- 历史压缩
    def _maybe_compact(self, scope: str):
        """历史（含摘要）超预算八成 → 把最老的一半折叠进情节摘要。"""
        budget = float(self.cfg["history_tokens"])
        rows = self.history.rows(scope)
        summary, _ = self.history.summary(scope)
        total = sum(llmmod.est_tokens(r[3]) for r in rows)
        total += llmmod.est_tokens(summary or "")
        if total <= budget * 0.8:
            return
        keep = budget * 0.4                    # 压缩后窗口保留的部分
        acc, cut = 0.0, len(rows)
        for i in range(len(rows) - 1, -1, -1):
            acc += llmmod.est_tokens(rows[i][3])
            if acc > keep:
                cut = i + 1
                break
        dropped = rows[:cut]
        if not dropped:
            return
        upto = dropped[-1][0]
        lines = "\n".join(
            (f"[{r[2]}] {r[3]}" if r[1] == "user" else f"我：{r[3]}")
            for r in dropped)
        try:
            new = (self._compactor)(summary, lines)
            new = str(new or "")[:int(self.cfg["summary_max_chars"])]
        except Exception as e:
            self.log(f"[bot] 历史压缩失败，改用硬裁兜底: {e}", )
            self.history.fold(scope, upto)
            return
        self.history.set_summary(scope, new, upto)
        self.history.fold(scope, upto)
        self.log(f"[bot] {scope} 记忆压缩：{len(dropped)} 行折叠进情节摘要，"
                 f"摘要 {len(new)} 字")

    def _api_compactor(self, old, convo: str) -> str:
        """默认压缩器：官方 API 一次性调用。"""
        prompt = SUMMARY_PROMPT.format(
            max=int(self.cfg["summary_max_chars"]), old=old or "（无）",
            rows=convo)
        return llmmod.chat_once(*llmmod.load_llm(self.cfg),
                                "你是情节摘要助手，只输出摘要本身。", prompt)

    # ---------------------------------------------------------------- 主流程
    def on_message(self, m: obmod.Msg):
        text = (m.text or "").strip()
        if not text:
            return
        if m.is_group and self.cfg["group_at_only"] and not m.at_me:
            return                          # 群里没被 @ 就不插话
        text = text[:int(self.cfg["max_input_chars"])]
        # 互动落 touch（scene 的闲置重置靠它）；user 级也记录活跃
        self.db.touch(m.scene_scope)
        self.db.touch(m.user_scope)
        self._maybe_compact(m.scene_scope)   # 先压缩再记入本条，防把新消息折走
        self.history.append(m.scene_scope, "user", m.speaker(), text)

        messages = self._build_messages(m)
        try:
            runner = lambda name, args: self._run_tool(name, args, m)
            reply = self._llm_call(messages, TOOLS, runner)
        except Exception as e:
            self.log(f"[bot] LLM 失败: {e}")
            reply = "（我有点走神了……稍后再试）"
        if not reply:
            reply = "……"
        self.history.append(m.scene_scope, "assistant", "", reply)
        with self._reply_lock:
            self.onebot.reply(m, reply)

    def _build_messages(self, m):
        scope = m.scene_scope
        sys_parts = []
        if self._role_prompt:
            sys_parts.append(self._role_prompt)
        sys_parts.append(NOTEBOOK_PROMPT)
        ctx = (f"## 当前上下文\n"
               f"- 对话场景：{m.scene_name()}；说话人：{m.speaker()}"
               f"{'（管理员）' if m.is_admin else ''}"
               f"{'；@了你' if m.at_me else ''}\n"
               f"- 工具里 scope=user 不传 target_user_id 时默认指当前说话人 {m.uid}")
        snap = self.db.snapshot(["global", m.user_scope, scope])
        sys_parts.append(ctx)
        sys_parts.append(snap if snap else "（笔记本当前是空的，还没有任何记录）")
        summary, seq_cov = self.history.summary(scope)
        if summary:
            sys_parts.append(f"## 更早对话的情节摘要（第 {seq_cov} 行记录之前）\n{summary}")
        sys_text = "\n\n".join(sys_parts)

        msgs = [{"role": "system", "content": sys_text}]
        # ---- 窗口装填：token 预算 + 轮数上限，从新往旧，成对保留 ----
        sys_t = llmmod.est_tokens(sys_text)
        max_ctx = int(self.cfg["max_context_tokens"])
        budget = min(max_ctx - sys_t - 1500,          # 1500 留给工具定义与回复
                     int(self.cfg["history_tokens"]) - llmmod.est_tokens(summary or ""))
        budget = max(budget, 600.0)
        rounds_cap = int(self.cfg["history_rounds"])
        picked, acc, rounds = [], 0.0, 0
        for r in reversed(self.history.rows(scope)):  # 最新在后
            t = llmmod.est_tokens(r[3])
            if acc + t > budget:
                break
            if r[1] == "user":
                if rounds >= rounds_cap:
                    break
                rounds += 1
            acc += t
            picked.append(r)
        if picked and picked[-1][1] == "assistant":   # 孤儿 assistant 行丢弃
            picked.pop()
        for seq, role, name, text in reversed(picked):
            if role == "user":
                msgs.append({"role": "user", "content": f"[{name}] {text}"})
            else:
                msgs.append({"role": "assistant", "content": text})
        return msgs


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if os.path.isfile(CONFIG_FILE):
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


def main():
    cfg = load_config()
    bot = Bot(cfg)
    bot.onebot.start()
    bot.log(f"[bot] 就绪：官方 API={cfg['api_base']} 模型={cfg['model']}；"
            f"数据库={cfg['db_path']}（笔记本，AI 自主读写）")
    try:
        while True:
            threading.Event().wait(3600)
    except KeyboardInterrupt:
        bot.log("[bot] 退出")


if __name__ == "__main__":
    main()
