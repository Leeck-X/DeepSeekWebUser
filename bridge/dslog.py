#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""结构化日志：时间 / 级别 / 来源 / 行为 / 标签 / 属性，环形缓冲 + JSONL 落盘。

每条记录形如：
  {"v":1,"seq":12,"ts":1763...,"time":"2026-11-22 14:30:00.123",
   "lvl":20,"level":"INFO","source":"client","action":"chat.request",
   "tags":["http","request"],"message":"收到请求","attrs":{...},"pid":123,"thread":"Thread-1"}
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


# DS_LOG_FILE 可把日志放到别处（server / panel 需用同一个值）
EVENT_FILE = os.path.abspath(
    os.environ.get("DS_LOG_FILE") or os.path.join(HERE, "events.jsonl"))

MAX_BYTES = _env_int("DS_LOG_MAX_BYTES", 8 * 1024 * 1024)   # 超过就轮转到 .1
MAX_MEMORY = _env_int("DS_LOG_MEMORY", 5000)                # 进程内保留最近 N 条
MAX_TEXT = 4000                   # 单条属性字符串上限，防止日志文件失控

LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "WARNING": 30, "ERROR": 40,
          "CRITICAL": 50}
LEVEL_NAMES = {10: "DEBUG", 20: "INFO", 30: "WARN", 40: "ERROR", 50: "ERROR"}

_lock = threading.RLock()
_ring = deque(maxlen=MAX_MEMORY)
_subs = {}
_seq = 0
_path = EVENT_FILE
_sizes = {}
_writes = 0
_last_error = ""


def configure(path: str | None = None, max_memory: int | None = None) -> None:
    """切换日志文件（测试用）；不传 path 则回到默认 events.jsonl。"""
    global _path, _ring
    with _lock:
        _path = os.path.abspath(path or EVENT_FILE)
        parent = os.path.dirname(_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if max_memory:
            _ring = deque(maxlen=max(100, int(max_memory)))


def event_path() -> str:
    """当前日志文件路径；面板等外部组件应使用它，不要自己拼 events.jsonl。"""
    return _path


def level_name(level) -> str:
    s = str(level or "INFO").upper()
    if s == "WARNING":
        return "WARN"
    return s if s in LEVELS else "INFO"


def _safe(value, depth: int = 0):
    """把属性变成可 JSON 序列化的短值。"""
    if depth > 4:
        return str(value)[:500]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) <= MAX_TEXT:
            return value
        return value[:MAX_TEXT] + f"…(+{len(value) - MAX_TEXT})"
    if isinstance(value, (list, tuple)):
        return [_safe(v, depth + 1) for v in list(value)[:80]]
    if isinstance(value, dict):
        return {str(k): _safe(v, depth + 1) for k, v in list(value.items())[:80]}
    return str(value)[:1000]


def _rotate(path: str) -> None:
    try:
        os.replace(path, path + ".1")
    except OSError:
        try:
            os.remove(path)
        except OSError:
            pass
    _sizes[path] = 0


def _write(rec: dict, path: str) -> None:
    global _writes, _last_error
    line = json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
    data = line.encode("utf-8")
    _writes += 1
    size = _sizes.get(path)
    if size is None or _writes % 200 == 0:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
    if size and size + len(data) > MAX_BYTES:
        # 缓存大小可能因其它进程清空/轮转而过期，轮转前先核对真实大小
        try:
            actual = os.path.getsize(path)
        except OSError:
            actual = 0
        if actual + len(data) > MAX_BYTES:
            _rotate(path)
            size = 0
        else:
            size = actual
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
        _sizes[path] = (size or 0) + len(data)
        _last_error = ""
    except Exception as e:          # 磁盘/权限问题不应该影响主流程
        if not _last_error:
            _last_error = str(e)
            try:
                sys.stderr.write(f"[dslog] 写日志失败: {e}\n")
            except Exception:
                pass


def emit(level, source, action, message: str = "", tags=None, **attrs) -> dict:
    """写入一条结构化日志，并通知订阅者。返回记录本身。"""
    global _seq
    lvl = level_name(level)
    now = time.time()
    with _lock:
        _seq += 1
        rec = {
            "v": 1,
            "seq": _seq,
            "ts": round(now, 3),
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
                    + ".%03d" % (int(now * 1000) % 1000),
            "lvl": LEVELS[lvl],
            "level": lvl,
            "source": str(source or "app"),
            "action": str(action or "log"),
            "tags": [str(t) for t in (tags or []) if str(t)],
            "message": str(message or ""),
            "attrs": _safe(attrs or {}),
            "pid": os.getpid(),
            "thread": threading.current_thread().name,
        }
        _ring.append(rec)
        path = _path
        subs = list(_subs.values())
        _write(rec, path)
    for fn in subs:
        try:
            fn(dict(rec))
        except Exception:
            pass
    return rec


def subscribe(fn):
    """注册实时回调；返回订阅 id，用于 unsubscribe。"""
    token = id(fn)
    with _lock:
        _subs[token] = fn
    return token


def unsubscribe(token) -> None:
    with _lock:
        _subs.pop(token, None)


def _tags_of(rec) -> list:
    tags = rec.get("tags") or []
    return tags if isinstance(tags, list) else [str(tags)]


def matches(rec: dict, levels=None, sources=None, tags=None, q: str = "") -> bool:
    """按级别集合 / 来源集合 / 标签（任一命中）/ 关键词过滤。"""
    if levels:
        lv = {level_name(x) for x in levels}
        if level_name(rec.get("level")) not in lv:
            return False
    if sources:
        src = {str(x) for x in sources}
        if str(rec.get("source")) not in src:
            return False
    if tags:
        want = [str(t).strip().lower() for t in tags if str(t).strip()]
        if want:
            have = [str(t).lower() for t in _tags_of(rec)]
            if not any(w in have for w in want):
                return False
    q = (q or "").strip().lower()
    if q:
        hay = " ".join([
            str(rec.get("message") or ""),
            str(rec.get("action") or ""),
            str(rec.get("source") or ""),
            " ".join(_tags_of(rec)),
            json.dumps(rec.get("attrs") or {}, ensure_ascii=False, default=str),
        ]).lower()
        if q not in hay:
            return False
    return True


def recent(limit: int = 300, **filters) -> list:
    with _lock:
        items = list(_ring)
    out = [r for r in items if matches(r, **filters)]
    return out[-max(1, int(limit)):]


def clear() -> None:
    """清空内存与 JSONL 文件（保留文件本身）。"""
    global _sizes
    with _lock:
        _ring.clear()
        try:
            with open(_path, "w", encoding="utf-8"):
                pass
        except Exception as e:
            if not _last_error:
                try:
                    sys.stderr.write(f"[dslog] 清空日志失败: {e}\n")
                except Exception:
                    pass
        _sizes[_path] = 0


def parse_line(line: str):
    line = (line or "").strip()
    if not line:
        return None
    try:
        rec = json.loads(line)
    except Exception:
        return None
    if not isinstance(rec, dict) or "time" not in rec:
        return None
    rec.setdefault("level", "INFO")
    rec.setdefault("source", "app")
    rec.setdefault("action", "log")
    rec.setdefault("tags", [])
    rec.setdefault("attrs", {})
    rec.setdefault("message", "")
    return rec


def read_tail(path: str | None = None, max_bytes: int = 256 * 1024) -> list:
    """读取文件末尾的若干字节（从完整行开始），返回解析后的记录。"""
    path = path or _path
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    start = max(0, size - max(1, int(max_bytes)))
    try:
        with open(path, "rb") as f:
            if start:
                f.seek(start)
                f.readline()          # 丢掉半行
            data = f.read()
    except OSError:
        return []
    out = []
    for raw in data.splitlines():
        rec = parse_line(raw.decode("utf-8", "replace"))
        if rec:
            out.append(rec)
    return out


class Tailer:
    """增量读取 JSONL，处理文件被清空/轮转的情况。"""

    def __init__(self, path: str | None = None, history_bytes: int = 256 * 1024):
        self.path = path or _path
        self.history_bytes = max(0, int(history_bytes))
        self.offset = 0
        self.buf = ""
        self.started = False

    def poll_once(self) -> list:
        try:
            size = os.path.getsize(self.path)
        except OSError:
            if self.started and self.offset:
                self.offset, self.buf = 0, ""
            return []

        if not self.started:
            self.started = True
            self.offset = max(0, size - self.history_bytes)
        elif size < self.offset:
            # 被清空或轮转：从头读新文件
            self.offset, self.buf = 0, ""

        if size == self.offset:
            return []
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read()
                self.offset = f.tell()
        except OSError:
            return []

        text = self.buf + data.decode("utf-8", "replace")
        lines = text.split("\n")
        self.buf = lines.pop()          # 最后一行可能还没写完
        if len(self.buf) > 2 * 1024 * 1024:
            self.buf = ""
        out = []
        for line in lines:
            rec = parse_line(line)
            if rec:
                out.append(rec)
        return out
