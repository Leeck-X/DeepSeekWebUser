#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tk 状态控制台 + 结构化日志台。

直接双击 panel.bat 即可：面板会优先连接已运行的 server.py，连不上就自己启动一个。
日志来自同目录的 events.jsonl，所以 server / bridge / agent / panel 的记录都会汇到一起。

日志字段：时间、级别、来源(source)、行为(action)、标签(tags)、属性(attrs)、进程/线程。
筛选：级别多选、来源、标签、关键词；可暂停、清空、导出、查看完整属性。
"""

from __future__ import annotations

import csv
import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque

try:
    import tkinter as tk
    from tkinter import filedialog, font as tkfont, messagebox, ttk
except Exception as _tk_exc:       # 允许无 tkinter 的环境编译/导入
    tk = None
    ttk = filedialog = messagebox = tkfont = None
    _TK_ERROR = str(_tk_exc)

import dslog

HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(HERE, "panel_settings.json")
EVENT_FILE = dslog.event_path()        # 跟随 DS_LOG_FILE，和 server 保持一致
SERVER_FILE = os.path.join(HERE, "server.py")
DEFAULT_HOST = os.environ.get("DS_WEB_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("DS_WEB_PORT", "8788"))
DEFAULT_KEY = os.environ.get("DS_WEB_KEY", "sk-webds")
DEFAULT_TRIGGER = int(os.environ.get("DS_CTX_TRIGGER", "90000"))

LEVELS = ["DEBUG", "INFO", "WARN", "ERROR"]
STAGE_LABELS = {"built": "构建", "queued": "排队", "picked": "已领取",
                "streaming": "生成中", "done": "完成", "error": "失败",
                "canceled": "已取消"}
SOURCES = ["server", "gateway", "bridge", "client", "agent", "panel"]
MAX_EVENTS = 5000
MAX_ROWS = 4000
UI_LEVEL_COLORS = {
    "DEBUG": "#7a7a7a",
    "INFO": "#1f3d2b",
    "WARN": "#b35c00",
    "ERROR": "#b00020",
}
GREEN, RED, ORANGE, GRAY = "#2e7d32", "#c62828", "#ef6c00", "#777777"


# ----------------------------------------------------------------------------
# 工具函数
# ----------------------------------------------------------------------------

def fmt_uptime(seconds) -> str:
    try:
        s = int(seconds or 0)
    except Exception:
        return "—"
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def open_path(path: str) -> None:
    try:
        if os.name == "nt":
            os.startfile(path)                       # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass


class ApiError(Exception):
    pass


def api_call(host: str, port: int, key: str, method: str, path: str,
             body=None, timeout: float = 5.0):
    url = f"http://{host}:{int(port)}{path}"
    data = None
    headers = {"Accept": "application/json", "X-Bridge-Key": key or "",
               "Authorization": "Bearer " + (key or "")}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw.decode("utf-8", "replace")) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            payload = {"error": {"message": raw.decode("utf-8", "replace")[:500]}}
        return e.code, payload
    except Exception as e:
        raise ApiError(str(getattr(e, "reason", e)))


class ServerProcess:
    """由面板启动/停止的 server.py 子进程。"""

    def __init__(self, host: str, port: int, key: str):
        self.host, self.port, self.key = host, port, key
        self.proc = None

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self):
        if self.alive():
            return
        env = os.environ.copy()
        env.update({
            "DS_WEB_HOST": self.host,
            "DS_WEB_PORT": str(self.port),
            "DS_WEB_KEY": self.key,
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
        })
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["start_new_session"] = True
        self.proc = subprocess.Popen(
            [sys.executable, SERVER_FILE],
            cwd=HERE, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            **kwargs)
        dslog.emit("INFO", "panel", "panel.server_start",
                   f"启动网关 {self.host}:{self.port}",
                   tags=["panel", "server"], host=self.host, port=self.port,
                   pid=self.proc.pid)

    def stop(self, timeout: float = 5.0):
        if not self.alive():
            self.proc = None
            return
        pid = self.proc.pid
        try:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=3)
        except Exception:
            pass
        dslog.emit("INFO", "panel", "panel.server_stop", "网关已停止",
                   tags=["panel", "server"], pid=pid)
        self.proc = None


class Tooltip:
    def __init__(self, widget, text: str, delay: int = 500):
        self.widget, self.text, self.delay = widget, text, delay
        self.tip = None
        self.after_id = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event=None):
        self._cancel()
        self.after_id = self.widget.after(self.delay, self._show)

    def _cancel(self):
        if self.after_id:
            try:
                self.widget.after_cancel(self.after_id)
            except Exception:
                pass
            self.after_id = None

    def _show(self):
        if self.tip or not self.text:
            return
        x = self.widget.winfo_rootx() + 12
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        self.tip = tk.Toplevel(self.widget)
        self.tip.wm_overrideredirect(True)
        self.tip.wm_geometry(f"+{x}+{y}")
        tk.Label(self.tip, text=self.text, justify="left", background="#ffffe0",
                 relief="solid", borderwidth=1, padx=6, pady=3,
                 font=("TkDefaultFont", 9)).pack()

    def _hide(self, _event=None):
        self._cancel()
        if self.tip:
            try:
                self.tip.destroy()
            except Exception:
                pass
            self.tip = None


# ----------------------------------------------------------------------------
# 主面板
# ----------------------------------------------------------------------------

class Panel:
    def __init__(self, root):
        self.root = root
        self.cfg = self.load_settings()
        self.events = deque(maxlen=MAX_EVENTS)
        self.row_records = {}
        self.row_ids = deque()
        self.row_seq = 0
        self.log_q = queue.Queue()
        self.connected = False
        self.owned = False
        self.proc = None
        self.busy = False
        self.has_active_job = False
        self.closing = False
        self.polling = False
        self.connecting = False
        self.cfg_loaded = False
        self.known_sources = set(SOURCES)
        self.known_tags = set()
        self.tail = dslog.Tailer(EVENT_FILE, history_bytes=256 * 1024)
        self.font = self.pick_font()

        self.build_ui()
        self.apply_settings()
        self.start_tail()
        self.log_event("INFO", "panel.start", "控制台已打开",
                       tags=["panel"], version="0.9.1", pid=os.getpid())
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(200, self.connect_or_start)
        self.root.after(400, self.poll_status)
        self.root.after(300, self.drain_logs)

    # ---------------------------------------------------------------- 外观
    def pick_font(self) -> str:
        try:
            families = set(tkfont.families(self.root))
        except Exception:
            families = set()
        for name in ("Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC",
                     "Noto Sans CJK SC", "WenQuanYi Micro Hei", "DejaVu Sans",
                     "Segoe UI", "Helvetica"):
            if name in families:
                return name
        return "TkDefaultFont"

    def build_ui(self):
        r = self.root
        r.title("DeepSeek Web 网关 · 状态与日志台")
        r.minsize(980, 640)
        style = ttk.Style(r)
        try:
            style.theme_use("vista" if os.name == "nt" else "clam")
        except Exception:
            pass
        style.configure("Treeview", rowheight=24, font=(self.font, 10))
        style.configure("Treeview.Heading", font=(self.font, 10, "bold"))
        style.configure("CardValue.TLabel", font=(self.font, 11, "bold"))
        style.configure("Small.TLabel", font=(self.font, 9), foreground=GRAY)
        style.configure("Title.TLabel", font=(self.font, 14, "bold"))
        try:
            tkfont.nametofont("TkDefaultFont").configure(family=self.font, size=10)
            tkfont.nametofont("TkTextFont").configure(family=self.font, size=10)
        except Exception:
            pass

        outer = ttk.Frame(r, padding=(10, 8))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(3, weight=1)

        # 标题
        head = ttk.Frame(outer)
        head.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(head, text="DeepSeek Web 网关", style="Title.TLabel").pack(side="left")
        self.busy_var = tk.StringVar(value="")
        ttk.Label(head, textvariable=self.busy_var,
                  foreground=ORANGE).pack(side="left", padx=12)
        self.conn_var = tk.StringVar(value="未连接")
        ttk.Label(head, textvariable=self.conn_var,
                  style="Small.TLabel").pack(side="right")

        # 连接与控制
        control = ttk.LabelFrame(outer, text="连接与控制", padding=(8, 6))
        control.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        control.columnconfigure(7, weight=1)

        ttk.Label(control, text="主机").grid(row=0, column=0, sticky="w")
        self.host_var = tk.StringVar(value=DEFAULT_HOST)
        self.host_entry = ttk.Entry(control, textvariable=self.host_var, width=13)
        self.host_entry.grid(row=0, column=1, padx=(4, 10))

        ttk.Label(control, text="端口").grid(row=0, column=2, sticky="w")
        self.port_var = tk.StringVar(value=str(DEFAULT_PORT))
        self.port_entry = ttk.Entry(control, textvariable=self.port_var, width=7)
        self.port_entry.grid(row=0, column=3, padx=(4, 10))

        ttk.Label(control, text="Key").grid(row=0, column=4, sticky="w")
        self.key_var = tk.StringVar(value=DEFAULT_KEY)
        self.key_entry = ttk.Entry(control, textvariable=self.key_var,
                                   width=18, show="•")
        self.key_entry.grid(row=0, column=5, padx=(4, 6))
        self.show_key_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(control, text="显示", variable=self.show_key_var,
                        command=self.toggle_key).grid(row=0, column=6, padx=(0, 10))

        self.btn_connect = ttk.Button(control, text="连接 / 启动", command=self.connect_or_start)
        self.btn_connect.grid(row=0, column=7, sticky="w")
        self.btn_stop = ttk.Button(control, text="停止网关", command=self.stop_server)
        self.btn_stop.grid(row=0, column=8, padx=4)

        actions = ttk.Frame(control)
        actions.grid(row=1, column=0, columnspan=9, sticky="ew", pady=(8, 0))
        self.btn_reload = ttk.Button(actions, text="重载设定",
                                     command=lambda: self.control("reload_role"))
        self.btn_reload.pack(side="left")
        self.btn_reset = ttk.Button(actions, text="重置同步",
                                    command=self.reset_sync)
        self.btn_reset.pack(side="left", padx=4)
        self.btn_compact = ttk.Button(actions, text="压缩上下文",
                                      command=self.compact)
        self.btn_compact.pack(side="left")
        self.btn_cancel = ttk.Button(actions, text="取消当前",
                                     command=self.cancel_task)
        self.btn_cancel.pack(side="left", padx=4)
        ttk.Button(actions, text="打开网页",
                   command=lambda: self.open_web()).pack(side="left", padx=(12, 4))
        ttk.Button(actions, text="复制 API",
                   command=self.copy_api).pack(side="left")
        ttk.Button(actions, text="日志目录",
                   command=lambda: open_path(HERE)).pack(side="left", padx=4)

        self.auto_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(actions, text="自动压缩", variable=self.auto_var).pack(
            side="left", padx=(18, 2))
        ttk.Label(actions, text="阈值").pack(side="left")
        self.trigger_var = tk.StringVar(value=str(DEFAULT_TRIGGER))
        ttk.Spinbox(actions, from_=1000, to=1000000, increment=5000,
                    textvariable=self.trigger_var, width=8).pack(side="left", padx=4)
        self.btn_config = ttk.Button(actions, text="应用", width=5,
                                     command=self.apply_config)
        self.btn_config.pack(side="left")
        self.autostop_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(actions, text="关闭面板时停止网关",
                        variable=self.autostop_var).pack(side="right")

        # 状态卡
        cards = ttk.Frame(outer)
        cards.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        for c in range(3):
            cards.columnconfigure(c, weight=1, uniform="cards")

        self.card_service, self.v_service = self.make_card(cards, "服务", 0, 0)
        self.card_bridge, self.v_bridge = self.make_card(cards, "浏览器桥", 0, 1)
        self.card_job, self.v_job = self.make_card(cards, "当前任务", 0, 2)
        self.card_ctx, self.v_ctx = self.make_card(cards, "上下文", 1, 0)
        self.card_queue, self.v_queue = self.make_card(cards, "队列 / 会话", 1, 1)
        self.card_role, self.v_role = self.make_card(cards, "设定 / 工具", 1, 2)

        self.ctx_bar = ttk.Progressbar(self.card_ctx, maximum=100, value=0)
        self.ctx_bar.pack(fill="x", pady=(4, 0))
        self.bridge_dot = tk.Label(self.card_bridge, text="●", foreground=GRAY,
                                   font=(self.font, 12))
        self.bridge_dot.place(relx=1.0, x=-8, y=2, anchor="ne")

        # 日志台
        logs = ttk.LabelFrame(outer, text="结构化日志", padding=(6, 4))
        logs.grid(row=3, column=0, sticky="nsew")
        logs.columnconfigure(0, weight=1)
        logs.rowconfigure(2, weight=1)
        logs.rowconfigure(3, weight=0)

        filters = ttk.Frame(logs)
        filters.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Label(filters, text="级别").pack(side="left")
        self.level_vars = {}
        for lv in LEVELS:
            var = tk.BooleanVar(value=(lv != "DEBUG"))
            self.level_vars[lv] = var
            ttk.Checkbutton(filters, text=lv, variable=var,
                            command=self.schedule_rebuild).pack(side="left")
        ttk.Label(filters, text="  来源").pack(side="left")
        self.source_var = tk.StringVar(value="全部")
        self.source_box = ttk.Combobox(filters, textvariable=self.source_var,
                                       values=["全部"] + SOURCES, width=10,
                                       state="normal")
        self.source_box.pack(side="left", padx=(2, 8))
        self.source_box.bind("<<ComboboxSelected>>", lambda e: self.schedule_rebuild())
        self.source_box.bind("<Return>", lambda e: self.schedule_rebuild())

        ttk.Label(filters, text="标签").pack(side="left")
        self.tag_var = tk.StringVar()
        self.tag_box = ttk.Combobox(filters, textvariable=self.tag_var,
                                    values=[], width=12, state="normal")
        self.tag_box.pack(side="left", padx=(2, 8))
        self.tag_var.trace_add("write", lambda *a: self.schedule_rebuild())

        ttk.Label(filters, text="搜索").pack(side="left")
        self.search_var = tk.StringVar()
        self.search_entry = ttk.Entry(filters, textvariable=self.search_var, width=28)
        self.search_entry.pack(side="left", padx=(2, 8), fill="x", expand=True)
        self.search_var.trace_add("write", lambda *a: self.schedule_rebuild())

        ttk.Button(filters, text="仅错误", width=7,
                   command=self.toggle_errors).pack(side="left", padx=2)
        self.pause_btn = ttk.Button(filters, text="暂停", width=6,
                                    command=self.toggle_pause)
        self.pause_btn.pack(side="left", padx=2)
        ttk.Button(filters, text="清空", width=6,
                   command=self.clear_logs).pack(side="left", padx=2)
        ttk.Button(filters, text="导出", width=6,
                   command=self.export_logs).pack(side="left", padx=2)
        self.autoscroll_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(filters, text="自动滚动",
                        variable=self.autoscroll_var).pack(side="left", padx=(8, 0))

        columns = ("time", "level", "source", "action", "tags", "message")
        self.tree = ttk.Treeview(logs, columns=columns, show="headings",
                                 selectmode="browse")
        headings = {"time": ("时间", 96), "level": ("级别", 60),
                    "source": ("来源", 80), "action": ("行为", 150),
                    "tags": ("标签", 130), "message": ("消息", 560)}
        for col, (title, width) in headings.items():
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, minwidth=50,
                             stretch=(col == "message"), anchor="w")
        for lv, color in UI_LEVEL_COLORS.items():
            self.tree.tag_configure(lv, foreground=color)
        self.tree.grid(row=2, column=0, sticky="nsew")
        yscroll = ttk.Scrollbar(logs, orient="vertical", command=self.tree.yview)
        yscroll.grid(row=2, column=1, sticky="ns")
        xscroll = ttk.Scrollbar(logs, orient="horizontal", command=self.tree.xview)
        xscroll.grid(row=2, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        self.tree.bind("<<TreeviewSelect>>", self.show_detail)
        self.tree.bind("<Double-1>", lambda e: self.show_detail())

        detail = ttk.LabelFrame(logs, text="选中日志的完整字段", padding=(4, 3))
        detail.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        detail.columnconfigure(0, weight=1)
        self.detail = tk.Text(detail, height=7, wrap="word", undo=False,
                              font=(self.mono_font(), 9))
        self.detail.grid(row=0, column=0, sticky="nsew")
        self.detail.configure(state="disabled", background="#fbfbfb")
        dscroll = ttk.Scrollbar(detail, orient="vertical", command=self.detail.yview)
        dscroll.grid(row=0, column=1, sticky="ns")
        self.detail.configure(yscrollcommand=dscroll.set)
        ttk.Button(detail, text="复制详情",
                   command=self.copy_detail).grid(row=0, column=2, sticky="n",
                                                   padx=(6, 0))

        footer = ttk.Frame(outer)
        footer.grid(row=4, column=0, sticky="ew", pady=(4, 0))
        self.footer_var = tk.StringVar(value="就绪")
        ttk.Label(footer, textvariable=self.footer_var,
                  style="Small.TLabel").pack(side="left")
        self.count_var = tk.StringVar(value="")
        ttk.Label(footer, textvariable=self.count_var,
                  style="Small.TLabel").pack(side="left", padx=12)
        ttk.Label(footer, text=EVENT_FILE, style="Small.TLabel").pack(side="right")

        # 快捷键
        r.bind("<Control-l>", lambda e: self.search_entry.focus_set())
        r.bind("<Control-k>", lambda e: self.clear_logs())
        r.bind("<F5>", lambda e: self.poll_status(force=True))
        for w in (self.btn_connect, self.btn_stop, self.btn_reload, self.btn_reset,
                  self.btn_compact, self.btn_cancel, self.btn_config):
            w.configure(takefocus=True)
        Tooltip(self.btn_connect, "连接已运行的网关；连不上就启动一个新进程")
        Tooltip(self.btn_stop, "只停止由本面板启动的网关")
        Tooltip(self.btn_compact, "立即让网页总结当前对话并换新对话")
        Tooltip(self.btn_cancel, "让网页立即停止生成，并结束当前请求")
        Tooltip(self.btn_reset, "清空同步状态、设定标记和上下文估算")

    def make_card(self, parent, title, row, col):
        frame = ttk.LabelFrame(parent, text=title, padding=(10, 5))
        frame.grid(row=row, column=col, sticky="nsew", padx=3, pady=3)
        var = tk.StringVar(value="—")
        ttk.Label(frame, textvariable=var, style="CardValue.TLabel").pack(
            anchor="w", fill="x")
        return frame, var

    def mono_font(self) -> str:
        try:
            families = set(tkfont.families(self.root))
        except Exception:
            families = set()
        for name in ("Consolas", "Cascadia Mono", "Menlo", "DejaVu Sans Mono",
                     "Courier New"):
            if name in families:
                return name
        return "TkFixedFont"

    # ---------------------------------------------------------------- 设置
    def load_settings(self) -> dict:
        base = {
            "host": DEFAULT_HOST, "port": DEFAULT_PORT, "key": DEFAULT_KEY,
            "geometry": "1280x820", "auto_stop": True,
            "levels": ["INFO", "WARN", "ERROR"], "source": "全部",
            "tag": "", "search": "", "auto_scroll": True,
            "ctx_auto": True, "ctx_trigger": DEFAULT_TRIGGER,
        }
        try:
            with open(SETTINGS_FILE, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                base.update({k: v for k, v in data.items() if k in base})
        except Exception:
            pass
        return base

    def save_settings(self):
        data = dict(self.cfg)
        data.update({
            "host": self.host_var.get().strip() or DEFAULT_HOST,
            "port": self.safe_int(self.port_var.get(), DEFAULT_PORT),
            "key": self.key_var.get().strip(),
            "geometry": self.root.geometry(),
            "auto_stop": bool(self.autostop_var.get()),
            "levels": [lv for lv, v in self.level_vars.items() if v.get()],
            "source": self.source_var.get().strip() or "全部",
            "tag": self.tag_var.get().strip(),
            "search": self.search_var.get().strip(),
            "auto_scroll": bool(self.autoscroll_var.get()),
            "ctx_auto": bool(self.auto_var.get()),
            "ctx_trigger": self.safe_int(self.trigger_var.get(), DEFAULT_TRIGGER),
        })
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def apply_settings(self):
        c = self.cfg
        self.host_var.set(str(c.get("host") or DEFAULT_HOST))
        self.port_var.set(str(c.get("port") or DEFAULT_PORT))
        self.key_var.set(str(c.get("key") or DEFAULT_KEY))
        self.autostop_var.set(bool(c.get("auto_stop", True)))
        self.auto_var.set(bool(c.get("ctx_auto", True)))
        self.trigger_var.set(str(c.get("ctx_trigger") or DEFAULT_TRIGGER))
        self.autoscroll_var.set(bool(c.get("auto_scroll", True)))
        self.source_var.set(str(c.get("source") or "全部"))
        self.tag_var.set(str(c.get("tag") or ""))
        self.search_var.set(str(c.get("search") or ""))
        levels = c.get("levels") or ["INFO", "WARN", "ERROR"]
        for lv, var in self.level_vars.items():
            var.set(lv in levels)
        src = self.source_var.get().strip()
        if src:
            self.known_sources.add(src)
        for t in re_split_tags(self.tag_var.get()):
            self.known_tags.add(t)
        self.refresh_filter_values()
        geom = str(c.get("geometry") or "")
        if "x" in geom:
            try:
                self.root.geometry(geom)
            except Exception:
                pass
        self.schedule_rebuild()

    @staticmethod
    def safe_int(value, default):
        try:
            return int(value)
        except Exception:
            return default

    # ---------------------------------------------------------------- 连接 / 进程
    def server_opts(self):
        return (self.host_var.get().strip() or DEFAULT_HOST,
                self.safe_int(self.port_var.get(), DEFAULT_PORT),
                self.key_var.get().strip())

    def connect_or_start(self):
        if self.closing or self.connecting:
            return
        self.connecting = True
        host, port, key = self.server_opts()
        self.footer_var.set(f"正在连接 {host}:{port} …")

        def work():
            try:
                code, data = api_call(host, port, key, "GET", "/status", timeout=1.5)
                err = None
            except ApiError as e:
                code, data, err = None, {}, str(e)
            self.root.after(0, lambda: self._after_connect(code, data, err))

        threading.Thread(target=work, daemon=True).start()

    def _after_connect(self, code, data, err):
        self.connecting = False
        if self.closing:
            return
        if code == 200:
            self.connected = True
            self.owned = False
            self.proc = None
            self.conn_var.set("已连接（外部网关）")
            self.apply_status(data or {})
            self.footer_var.set("已连接现有网关")
            self.log_event("INFO", "panel.connect", "已连接现有网关",
                           tags=["panel"], host=self.host_var.get(),
                           port=self.port_var.get())
            self.update_buttons()
            return
        if code == 401:
            self.connected = False
            self.conn_var.set("Key 不匹配")
            self.footer_var.set("服务在运行，但 Key 不一致；请修改 Key 后重试")
            self.update_buttons()
            return
        # 没有服务：如果本面板已经拥有一个进程，等它启动
        if self.owned and self.proc and self.proc.alive():
            self.footer_var.set("网关启动中…")
            return
        self.start_server(err)

    def start_server(self, reason=""):
        host, port, key = self.server_opts()
        self.proc = ServerProcess(host, port, key)
        try:
            self.proc.start()
        except Exception as e:
            self.footer_var.set(f"启动失败：{e}")
            self.log_event("ERROR", "panel.server_error", str(e),
                           tags=["panel", "server", "error"], error=str(e))
            self.proc = None
            self.owned = False
            self.update_buttons()
            return
        self.owned = True
        self.conn_var.set("启动中…")
        self.footer_var.set(f"已启动网关进程（{reason or '本地未运行'}），等待就绪…")
        self.log_event("INFO", "panel.server_spawn", "已启动网关子进程",
                       tags=["panel", "server"], host=host, port=port,
                       pid=self.proc.proc.pid if self.proc.proc else None)
        self.update_buttons()

    def stop_server(self):
        if not self.owned:
            messagebox.showinfo("停止网关",
                                "当前连接的是外部启动的网关，请到对应窗口停止。")
            return
        if self.proc and self.proc.alive():
            if not messagebox.askyesno("停止网关", "确定停止由本面板启动的网关吗？\n"
                                                   "浏览器桥会暂时显示离线。"):
                return
            self.proc.stop()
        self.owned = False
        self.connected = False
        self.conn_var.set("已停止")
        self.bridge_dot.configure(foreground=GRAY)
        self.v_bridge.set("未连接")
        self.v_service.set("已停止")
        self.v_job.set("—")
        self.footer_var.set("网关已停止")
        self.update_buttons()

    def update_buttons(self):
        can = self.connected
        state = tk.NORMAL if can else tk.DISABLED
        for b in (self.btn_reload, self.btn_reset, self.btn_compact, self.btn_config):
            b.configure(state=state)
        self.btn_cancel.configure(
            state=state if self.has_active_job else tk.DISABLED)
        self.btn_stop.configure(
            state=tk.NORMAL if (self.owned and self.proc and self.proc.alive())
            else tk.DISABLED)
        self.btn_connect.configure(state=tk.DISABLED if self.connecting else tk.NORMAL)

    # ---------------------------------------------------------------- 状态轮询
    def poll_status(self, force: bool = False):
        if self.closing:
            return
        if self.polling:
            # 已有一次轮询在飞，等它回来自己续上，避免出现两条轮询链
            if not force:
                self.root.after(1000, self.poll_status)
            return
        self.polling = True
        host, port, key = self.server_opts()

        def work():
            try:
                code, data = api_call(host, port, key, "GET", "/status", timeout=2.0)
                err = None
            except ApiError as e:
                code, data, err = None, {}, str(e)
            self.root.after(0, lambda: self._after_status(code, data, err))

        threading.Thread(target=work, daemon=True).start()

    def _after_status(self, code, data, err):
        self.polling = False
        if self.closing:
            return
        if code == 200:
            self.connected = True
            self.apply_status(data or {})
            if self.owned:
                self.conn_var.set("已连接（本面板启动）")
            else:
                self.conn_var.set("已连接（外部网关）")
        else:
            self.connected = False
            if code == 401:
                self.conn_var.set("Key 不匹配")
            elif self.owned and self.proc and not self.proc.alive():
                self.conn_var.set("网关进程已退出")
                self.footer_var.set("网关进程已退出，查看 server.log / events.jsonl")
            elif self.owned:
                self.conn_var.set("启动中…")
            else:
                self.conn_var.set("未连接")
            self.bridge_dot.configure(foreground=GRAY)
            self.v_bridge.set("离线")
            self.has_active_job = False
        self.update_buttons()
        if not self.closing:
            self.root.after(1000, self.poll_status)

    def apply_status(self, st: dict):
        host = st.get("host") or self.host_var.get()
        port = st.get("port") or self.port_var.get()
        self.v_service.set(f"运行中 · {host}:{port} · {fmt_uptime(st.get('uptime'))}")

        bridge = st.get("bridge") or {}
        online = bool(bridge.get("online"))
        age = bridge.get("age")
        if online:
            self.v_bridge.set(f"在线 · {age:.1f}s 前心跳" if age is not None else "在线")
            self.bridge_dot.configure(foreground=GREEN)
        else:
            self.v_bridge.set("离线" + (f" · {age:.0f}s 前" if age is not None else ""))
            self.bridge_dot.configure(foreground=RED)

        jobs = st.get("jobs") or []
        self.has_active_job = bool(jobs)
        job = jobs[0] if jobs else st.get("last_job")
        if job:
            stage = STAGE_LABELS.get(job.get("stage"), job.get("stage"))
            self.v_job.set(
                f"{job.get('id')} · {stage} · "
                f"{job.get('content_chars', 0)}字 · {job.get('age', 0)}s")
        else:
            self.v_job.set("空闲")

        ctx = st.get("ctx") or {}
        trigger = ctx.get("trigger") or 1
        pct = float(ctx.get("percent") or 0)
        self.v_ctx.set(f"{int(ctx.get('tokens', 0))} / {int(trigger)} tokens "
                       f"({pct:.1f}%) · 压缩 {ctx.get('rollovers', 0)} 次")
        self.ctx_bar.configure(value=max(0.0, min(100.0, pct)))

        stats = st.get("stats") or {}
        self.v_queue.set(
            f"等待 {st.get('queue', 0)} · {'繁忙' if st.get('busy') else '空闲'} · "
            f"请求 {stats.get('requests', 0)} / 错误 {stats.get('errors', 0)}")

        role = st.get("role") or {}
        tools = st.get("tools") or {}
        sync = st.get("sync") or {}
        rname = role.get("name") or "未加载"
        rchars = role.get("chars") or 0
        if tools.get("attached"):
            tinfo = f"工具 {len(tools.get('names') or [])} 个"
        else:
            tinfo = "工具未下发"
        self.v_role.set(f"{rname} · {rchars} 字 · {tinfo} · 同步 {sync.get('messages', 0)} 条")

        if not self.cfg_loaded:
            self.auto_var.set(bool(ctx.get("auto")))
            self.trigger_var.set(str(ctx.get("trigger") or DEFAULT_TRIGGER))
            self.cfg_loaded = True

    # ---------------------------------------------------------------- 控制
    def control(self, action: str, **kw):
        if self.closing:
            return
        if not self.connected:
            self.footer_var.set("未连接网关，无法执行控制")
            return
        if self.busy:
            self.footer_var.set("上一个操作还没结束")
            return
        host, port, key = self.server_opts()
        timeout = 340 if action == "compact" else 10
        self.busy = True
        self.busy_var.set(f"正在执行 {action}…")
        self.update_buttons()
        self.log_event("INFO", "panel.control", f"请求 {action}",
                       tags=["panel", "control"], action_name=action, **kw)

        def work():
            try:
                code, data = api_call(host, port, key, "POST", "/control",
                                      {"action": action, **kw}, timeout=timeout)
                err = None
            except ApiError as e:
                code, data, err = None, {}, str(e)
            self.root.after(0, lambda: self._after_control(action, code, data, err))

        threading.Thread(target=work, daemon=True).start()

    def _after_control(self, action, code, data, err):
        self.busy = False
        self.busy_var.set("")
        self.update_buttons()
        if err:
            self.footer_var.set(f"{action} 失败：{err}")
            self.log_event("ERROR", "panel.control_fail", f"{action} 失败：{err}",
                           tags=["panel", "control", "error"], action_name=action,
                           error=err)
            return
        ok = code == 200
        msg = ""
        if isinstance(data, dict):
            if data.get("error"):
                msg = str((data.get("error") or {}).get("message") or data.get("error"))
            elif data.get("role"):
                msg = f"设定已重载：{data['role'].get('name')}（{data['role'].get('chars')} 字）"
            elif data.get("config"):
                c = data["config"]
                msg = f"已应用：自动压缩={c.get('ctx_auto')}，阈值={c.get('ctx_trigger')}"
            elif action == "cancel":
                if data.get("canceled"):
                    msg = f"已取消任务 {data['canceled']}"
                elif data.get("message"):
                    msg = str(data["message"])
            elif action == "compact":
                msg = "压缩已取消" if data.get("canceled") else "上下文压缩完成"
            elif action == "reset":
                msg = "同步状态已重置"
        if not msg:
            msg = f"{action} {'完成' if ok else '失败（HTTP %s）' % code}"
        self.footer_var.set(msg)
        self.log_event("INFO" if ok else "WARN", "panel.control_done", msg,
                       tags=["panel", "control"], action_name=action,
                       ok=ok, code=code)
        if action == "clear_logs" and ok:
            self.clear_view()
        self.poll_status(force=True)

    def apply_config(self):
        try:
            trigger = int(self.trigger_var.get())
        except Exception:
            self.footer_var.set("阈值必须是数字")
            return
        trigger = max(1000, min(1000000, trigger))
        self.trigger_var.set(str(trigger))
        self.control("config", ctx_auto=bool(self.auto_var.get()),
                     ctx_trigger=trigger)
        self.cfg_loaded = True

    def reset_sync(self):
        if not messagebox.askyesno(
                "重置同步",
                "将清空：网页已知消息、设定已上传标记、工具下发标记、上下文估算。\n"
                "不会删除网页里的对话。下一次请求会重新上传设定。\n\n继续？"):
            return
        self.control("reset")

    def compact(self):
        if not messagebox.askyesno(
                "压缩上下文",
                "将让网页总结当前对话，然后切换到新对话。\n"
                "可能需要一到几分钟，期间不要关闭浏览器。\n\n继续？"):
            return
        self.control("compact")

    def cancel_task(self):
        if not messagebox.askyesno(
                "取消当前任务",
                "将让网页立即停止生成，并结束当前请求。\n"
                "已生成的部分不会保存。\n\n继续？"):
            return
        self.control("cancel")

    def copy_api(self):
        host, port, _ = self.server_opts()
        text = f"http://{host}:{port}/v1"
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.footer_var.set("已复制：" + text)
            self.log_event("INFO", "panel.copy_api", text, tags=["panel"])
        except Exception as e:
            self.footer_var.set(f"复制失败：{e}")

    def open_web(self):
        import webbrowser
        webbrowser.open("https://chat.deepseek.com/")
        self.log_event("INFO", "panel.open_web", "打开 DeepSeek 网页", tags=["panel"])

    def toggle_key(self):
        self.key_entry.configure(show="" if self.show_key_var.get() else "•")

    # ---------------------------------------------------------------- 日志读取
    def start_tail(self):
        def work():
            while not self.closing:
                try:
                    for rec in self.tail.poll_once():
                        self.log_q.put(rec)
                except Exception:
                    pass
                time.sleep(0.35)

        threading.Thread(target=work, daemon=True).start()

    def drain_logs(self):
        if self.closing:
            return
        n = 0
        while n < 250:
            try:
                rec = self.log_q.get_nowait()
            except queue.Empty:
                break
            self.events.append(rec)
            if not self.paused() and self.match(rec):
                self.insert_row(rec)
            n += 1
        self.update_count()
        self.root.after(80 if n >= 250 else 200, self.drain_logs)

    def paused(self) -> bool:
        return getattr(self, "_paused", False)

    def refresh_filter_values(self):
        """来源/标签下拉框跟随实际出现过的值，避免手输。"""
        self.source_box.configure(
            values=["全部"] + sorted(self.known_sources - {"全部"}))
        tags = sorted(self.known_tags)
        self.tag_box.configure(values=tags[:300])

    def note_filter_values(self, rec: dict):
        changed = False
        src = str(rec.get("source") or "")
        if src and src not in self.known_sources:
            self.known_sources.add(src)
            changed = True
        for t in rec.get("tags") or []:
            t = str(t)
            if t and t not in self.known_tags:
                self.known_tags.add(t)
                changed = True
        if changed:
            self.refresh_filter_values()

    def toggle_errors(self):
        """一键只看错误；再点一次恢复 INFO/WARN/ERROR。"""
        only_err = self.level_vars["ERROR"].get() and not any(
            self.level_vars[lv].get() for lv in ("DEBUG", "INFO", "WARN"))
        for lv in LEVELS:
            self.level_vars[lv].set(lv == "ERROR")
        if only_err:
            for lv in ("INFO", "WARN"):
                self.level_vars[lv].set(True)
        self.schedule_rebuild()

    def toggle_pause(self):
        self._paused = not self.paused()
        self.pause_btn.configure(text="继续" if self.paused() else "暂停")
        self.footer_var.set("日志已暂停（仍在后台记录）" if self.paused() else "日志已继续")
        if not self.paused():
            self.schedule_rebuild()

    def match(self, rec: dict) -> bool:
        levels = [lv for lv, var in self.level_vars.items() if var.get()]
        if not levels:
            return False
        source = self.source_var.get().strip()
        tags = [t for t in re_split_tags(self.tag_var.get())]
        q = self.search_var.get().strip()
        return dslog.matches(rec, levels=levels,
                             sources=None if source in ("", "全部") else [source],
                             tags=tags or None, q=q)

    def insert_row(self, rec: dict):
        iid = str(self.row_seq)
        self.row_seq += 1
        self.note_filter_values(rec)
        tags = rec.get("tags") or []
        self.tree.insert("", "end", iid=iid, tags=(rec.get("level", "INFO"),), values=(
            str(rec.get("time", ""))[11:],
            rec.get("level", ""),
            rec.get("source", ""),
            rec.get("action", ""),
            ",".join(str(t) for t in tags),
            one_line(rec.get("message", ""), 400),
        ))
        self.row_records[iid] = rec
        self.row_ids.append(iid)
        while len(self.row_ids) > MAX_ROWS:
            old = self.row_ids.popleft()
            self.row_records.pop(old, None)
            try:
                self.tree.delete(old)
            except Exception:
                pass
        if self.autoscroll_var.get():
            try:
                self.tree.see(iid)
            except Exception:
                pass

    def schedule_rebuild(self):
        if self.closing:
            return
        if getattr(self, "_rebuild_after", None):
            try:
                self.root.after_cancel(self._rebuild_after)
            except Exception:
                pass
        self._rebuild_after = self.root.after(220, self.rebuild)

    def rebuild(self):
        self._rebuild_after = None
        if self.closing:
            return
        children = self.tree.get_children()
        if children:
            self.tree.delete(*children)
        self.row_records.clear()
        self.row_ids.clear()
        for rec in list(self.events):
            if self.match(rec):
                self.insert_row(rec)
        self.update_count()

    def update_count(self):
        shown = len(self.row_ids)
        total = len(self.events)
        counts = {lv: 0 for lv in LEVELS}
        for rec in self.events:
            lv = rec.get("level") or "INFO"
            counts[lv] = counts.get(lv, 0) + 1
        suffix = "（已暂停）" if self.paused() else ""
        self.count_var.set(
            f"显示 {shown} / 缓存 {total} · "
            f"D{counts['DEBUG']} I{counts['INFO']} "
            f"W{counts['WARN']} E{counts['ERROR']}{suffix}")

    def show_detail(self, _event=None):
        sel = self.tree.selection()
        if not sel:
            return
        rec = self.row_records.get(sel[0])
        if not rec:
            return
        text = json.dumps(rec, ensure_ascii=False, indent=2)
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", text)
        self.detail.configure(state="disabled")

    def copy_detail(self):
        sel = self.tree.selection()
        if not sel:
            return
        rec = self.row_records.get(sel[0])
        if not rec:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(json.dumps(rec, ensure_ascii=False, indent=2))
            self.footer_var.set("已复制选中日志详情")
        except Exception as e:
            self.footer_var.set(f"复制失败：{e}")

    def clear_logs(self):
        if not messagebox.askyesno("清空日志", "清空 events.jsonl 和当前日志视图？\n"
                                              "server.log 不受影响。"):
            return
        if self.connected:
            self.control("clear_logs")
        else:
            dslog.clear()
            self.clear_view()
            self.footer_var.set("日志已清空")

    def clear_view(self):
        self.events.clear()
        children = self.tree.get_children()
        if children:
            self.tree.delete(*children)
        self.row_records.clear()
        self.row_ids.clear()
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.configure(state="disabled")
        self.update_count()
        try:
            self.tail.offset = os.path.getsize(EVENT_FILE)
            self.tail.buf = ""
        except Exception:
            self.tail.offset = 0
            self.tail.buf = ""

    def export_logs(self):
        path = filedialog.asksaveasfilename(
            title="导出日志",
            defaultextension=".jsonl",
            initialfile=time.strftime("logs_%Y%m%d_%H%M%S.jsonl"),
            filetypes=[("JSON Lines", "*.jsonl"), ("CSV", "*.csv"),
                       ("所有文件", "*.*")])
        if not path:
            return
        records = [r for r in self.events if self.match(r)]
        try:
            if path.lower().endswith(".csv"):
                with open(path, "w", encoding="utf-8-sig", newline="") as f:
                    w = csv.writer(f)
                    w.writerow(["time", "level", "source", "action", "tags",
                                "message", "attrs", "pid", "thread"])
                    for r in records:
                        w.writerow([r.get("time"), r.get("level"), r.get("source"),
                                    r.get("action"),
                                    ",".join(str(t) for t in (r.get("tags") or [])),
                                    r.get("message"),
                                    json.dumps(r.get("attrs") or {}, ensure_ascii=False),
                                    r.get("pid"), r.get("thread")])
            else:
                with open(path, "w", encoding="utf-8") as f:
                    for r in records:
                        f.write(json.dumps(r, ensure_ascii=False) + "\n")
            self.footer_var.set(f"已导出 {len(records)} 条日志 → {path}")
            self.log_event("INFO", "panel.export", "导出日志",
                           tags=["panel", "log"], count=len(records), file=path)
        except Exception as e:
            messagebox.showerror("导出失败", str(e))

    def log_event(self, level, action, message, tags=None, **attrs):
        try:
            dslog.emit(level, "panel", action, message,
                       tags=tags or ["panel"], **attrs)
        except Exception:
            pass

    # ---------------------------------------------------------------- 关闭
    def on_close(self):
        self.closing = True
        self.save_settings()
        self.log_event("INFO", "panel.stop", "控制台关闭", tags=["panel"])
        if self.owned and self.autostop_var.get() and self.proc:
            self.proc.stop()
        try:
            self.root.destroy()
        except Exception:
            pass


def re_split_tags(text: str):
    return [x.strip() for x in str(text or "").replace("，", ",").split(",") if x.strip()]


def one_line(text, limit=400) -> str:
    s = str(text or "").replace("\r", " ").replace("\n", " ⏎ ")
    return s if len(s) <= limit else s[:limit] + "…"


def enable_dpi():
    if sys.platform == "win32":
        try:
            import ctypes
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def main() -> int:
    if tk is None:
        print("需要 tkinter（Windows 官方 Python 自带）。导入失败："
              + getattr(globals(), "_TK_ERROR", ""))
        return 1
    enable_dpi()
    root = tk.Tk()
    Panel(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
