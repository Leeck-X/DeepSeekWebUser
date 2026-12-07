#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OneBot v11 反向 WS 适配层。

职责：
  - 起 WS 服务端，等 OneBot 实现（NapCat / LLOneBot / Lagrange）连进来
  - 解析 message 事件（群聊/私聊、发送者、群身份、@机器人）
  - 把事件折叠成 Msg 上下文交给业务层（bot.py）
  - 提供 reply / 主动发消息能力（动作带 echo，可等待回执）

合理利用 OneBot 的原生字段：
  user_id / group_id / message_id / sender.nickname / sender.card（群名片）
  / sender.role（owner|admin|member → 管理员判定）
  / at 段落里 qq == self_id → @机器人
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid

import ws as wsmod

CQ_AT = re.compile(r"\[CQ:at,qq=(\d+)[^\]]*\]")


class Msg:
    """一条群/私聊消息的折叠上下文。"""

    __slots__ = ("is_group", "scene_id", "scene_scope", "user_scope",
                 "uid", "nick", "card", "role", "is_admin", "at_me",
                 "text", "message_id", "raw")

    def __init__(self, raw: dict, admins):
        self.raw = raw
        self.uid = raw.get("user_id") or (raw.get("sender") or {}).get("user_id")
        sender = raw.get("sender") or {}
        self.nick = sender.get("nickname") or str(self.uid)
        self.card = sender.get("card") or ""
        self.role = sender.get("role") or "member"       # 群身份
        self.message_id = raw.get("message_id")
        self.is_group = raw.get("message_type") == "group"
        self.scene_id = raw.get("group_id") if self.is_group else self.uid
        self.scene_scope = (f"scene:g:{self.scene_id}" if self.is_group
                            else f"scene:u:{self.scene_id}")
        self.user_scope = f"user:{self.uid}"
        self.at_me = raw.get("at_me") or False
        # 群主/管理员（OneBot 群角色）或配置名单
        self.is_admin = self.uid in admins or self.role in ("admin", "owner")

    def speaker(self) -> str:
        name = self.card or self.nick
        return f"{name}（{self.uid}）"

    def scene_name(self) -> str:
        return f"群 {self.scene_id}" if self.is_group else f"与 {self.speaker()} 的私聊"


def plain_text(message) -> tuple[str, list]:
    """OneBot message（段落数组或 CQ 字符串）→ (纯文本, @的qq列表)。"""
    ats = []
    if isinstance(message, list):
        parts = []
        for seg in message:
            t = seg.get("type", "")
            d = seg.get("data") or {}
            if t == "text":
                parts.append(d.get("text", ""))
            elif t == "at":
                ats.append(str(d.get("qq", "")))
                parts.append(f"@{d.get('qq', '')} ")
            elif t == "reply":
                pass                        # 引用回复的标记不进正文
            else:
                parts.append(f"[{t}]")      # 图片/表情等占位
        text = "".join(parts)
    else:
        text = str(message or "")
        ats += CQ_AT.findall(text)
        text = CQ_AT.sub(lambda m: f"@{m.group(1)} ", text)
    return text.strip(), ats


class OneBotServer:
    """反向 WS 服务端。业务层把回调挂到 on_message。"""

    def __init__(self, host, port, admins, on_message, logger=print):
        self.host, self.port = host, port
        self.admins = set(admins or [])
        self.on_message = on_message        # on_message(msg: Msg)
        self.log = logger
        self.self_id = None
        self._pending = {}                  # echo -> (event, slot)
        self._plock = threading.Lock()
        self._conn = None
        self._srv = wsmod.WsServer(host, port, on_conn=self._client_loop)

    # ---------------------------------------------------------------- 生命周期
    def start(self):
        self._srv.start()
        self.log(f"[onebot] 反向 WS 监听 ws://{self.host}:{self.port}/ "
                 f"（OneBot 实现里配置\"反向 WebSocket\"指向这里）")

    def stop(self):
        self._srv.stop()

    def connected(self) -> bool:
        return self._conn is not None and not self._conn.closed

    # ---------------------------------------------------------------- 连接循环
    def _client_loop(self, conn, path):
        self.log(f"[onebot] OneBot 实现已连入（{path}），开始接收事件")
        self._conn = conn
        while not conn.closed:
            text = conn.recv_text()
            if text is None:
                break
            try:
                data = json.loads(text)
            except Exception:
                self.log(f"[onebot] 非 JSON 帧已忽略: {text[:80]}")
                continue
            if "echo" in data and ("status" in data or "retcode" in data):
                self._resolve(data)         # 动作回执
            else:
                threading.Thread(target=self._dispatch, args=(data,),
                                 daemon=True).start()
        if self._conn is conn:
            self._conn = None
        self.log("[onebot] 连接已断开")

    def _dispatch(self, data: dict):
        if data.get("post_type") != "message":
            return                           # 心跳/通知事件不处理
        if self.self_id is None and data.get("self_id"):
            self.self_id = data["self_id"]
        msg = Msg(data, self.admins)
        text, ats = plain_text(data.get("message"))
        msg.text = text
        if self.self_id and str(self.self_id) in ats:
            msg.at_me = True
        try:
            self.on_message(msg)
        except Exception as e:
            self.log(f"[onebot] 处理消息异常: {e}")

    # ---------------------------------------------------------------- 发送
    def _call(self, action: str, params: dict, timeout: float = 10.0):
        """发送动作并等回执（失败/超时返回 None）。"""
        echo = uuid.uuid4().hex[:12]
        slot = {}
        with self._plock:
            self._pending[echo] = (threading.Event(), slot)
        ok = self._send(json.dumps({"action": action, "params": params,
                                    "echo": echo}, ensure_ascii=False))
        if not ok:
            with self._plock:
                self._pending.pop(echo, None)
            return None
        ev, slot = self._pending[echo]
        ev.wait(timeout)
        with self._plock:
            self._pending.pop(echo, None)
        return slot.get("data")

    def _resolve(self, data: dict):
        echo = data.get("echo")
        with self._plock:
            hit = self._pending.get(echo)
        if hit:
            ev, slot = hit
            slot["data"] = data
            ev.set()

    def _send(self, text: str) -> bool:
        if not self.connected():
            self.log("[onebot] 没有活动连接，丢弃发送")
            return False
        try:
            self._conn.send_text(text)
            return True
        except Exception as e:
            self.log(f"[onebot] 发送失败: {e}")
            return False

    # ---------------------------------------------------------------- 对外动作
    def send_group(self, group_id, text: str, reply_to=None):
        msg = []
        if reply_to:
            msg.append({"type": "reply", "data": {"id": reply_to}})
        msg.append({"type": "text", "data": {"text": text}})
        return self._call("send_group_msg",
                           {"group_id": group_id, "message": msg})

    def send_private(self, user_id, text: str, reply_to=None):
        msg = []
        if reply_to:
            msg.append({"type": "reply", "data": {"id": reply_to}})
        msg.append({"type": "text", "data": {"text": text}})
        return self._call("send_private_msg",
                          {"user_id": user_id, "message": msg})

    def reply(self, m: Msg, text: str):
        """按来源回复（群聊带引用）。"""
        if m.is_group:
            return self.send_group(m.scene_id, text, reply_to=m.message_id)
        return self.send_private(m.uid, text, reply_to=m.message_id)
