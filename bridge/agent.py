#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DeepSeek Web 手搓 Agent（CLI）

把现有网关当"纯文本模型"，协议自己定：模型每轮只输出一条 >> 命令，
本地执行后把结果回灌。不依赖 function calling，也不依赖客户端 tools。

用法：
  python agent.py "把 a.txt 里的 hello 改成 world"
  python agent.py --steps 12 --auto
  python agent.py                       # 交互模式（/exit 退出）

工作目录默认就是 agent.py 所在的 workspace，可用 --workdir 改。

环境变量：
  DS_WEB_URL  默认 http://127.0.0.1:8788/v1
  DS_WEB_KEY  默认 sk-webds

前提：
  1. server.py 已启动（agent.py 会带 X-No-Role 头跳过角色设定）
  2. 网页停在对话页，油猴面板已点"启动"
  3. 跑 agent 时不要同时用 Trae 调同一个网关（网页只有一条对话）
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import dslog

BASE = os.environ.get("DS_WEB_URL", "http://127.0.0.1:8788/v1")
KEY = os.environ.get("DS_WEB_KEY", "sk-webds")
MODEL = "deepseek-web"

HERE = os.path.dirname(os.path.abspath(__file__))   # 默认工作目录 = 本 workspace

REQUEST_TIMEOUT = 330      # 服务端单轮上限 300s，留点余量
RUN_TIMEOUT = 60           # run 默认超时，模型可用 run <秒> :: <命令> 自己指定
RUN_TIMEOUT_MAX = 1800     # 模型能指定的最大超时
MAX_SHOW_LINES = 300       # 命令输出在终端最多实时显示多少行
MAX_RUN_LINES = 2000       # 命令输出超过这么多行就判定跑飞，直接终止
MAX_STEP_REPORT = 4000     # 回灌给模型的工具输出上限（网关单段上限 6000）
MAX_READ_LINES = 200       # 单次 readrange 最多返回多少行
MAX_UPLOAD_BYTES = 100 * 1024 * 1024   # readupload 单文件上限（网页端限制 100MB）
SNIPPET_LINES = 40         # readupload 回传的开头片段行数
TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".py", ".js", ".ts", ".jsx", ".tsx", ".json",
    ".csv", ".log", ".bat", ".cmd", ".ps1", ".sh", ".html", ".htm", ".css",
    ".xml", ".yml", ".yaml", ".ini", ".cfg", ".conf", ".toml", ".sql",
    ".java", ".c", ".h", ".cpp", ".hpp", ".go", ".rs", ".php", ".rb",
    ".vue", ".gradle", ".properties", ".gitignore",
}


def ev(level: str, action: str, message: str, tags=None, **attrs) -> None:
    """Agent 的结构化日志；Tk 控制台会通过 events.jsonl 读到。"""
    try:
        dslog.emit(level, "agent", action, message,
                   tags=tags or ["agent"], **attrs)
    except Exception:
        pass


# ----------------------------------------------------------------------------
# 终端输出：命令保留 >>，正文统一加 │，行首对齐
# ----------------------------------------------------------------------------

class LivePrinter:
    """模型回复边收边打印：命令行原样带 >>，正文行加 │ 标记，前缀宽度对齐。"""

    def __init__(self, first_prefix: str = ""):
        self.first_prefix = first_prefix
        self.rest_prefix = " " * len(first_prefix)
        self.buf = ""
        self.line_open = False
        self.first = True

    def feed(self, text: str):
        self.buf += text
        while True:
            if not self.line_open:
                stripped = self.buf.lstrip(" \t")
                if not stripped:
                    return
                if stripped.startswith(">") and len(stripped) < 2:
                    return      # 还看不出是 >> 还是普通文本，再等一个字符
                if stripped.startswith(">>") and len(stripped) < 3:
                    return      # >>>>>>> REPLACE 这类块内标记不是命令，等第三个字符再判断
                command = stripped.startswith(">>") and not stripped.startswith(">>>")
                prefix = self.first_prefix if self.first else self.rest_prefix
                self.first = False
                sys.stdout.write(prefix + ("" if command else "│ "))
                sys.stdout.flush()
                self.line_open = True
            idx = self.buf.find("\n")
            if idx < 0:
                if self.buf:
                    sys.stdout.write(self.buf)
                    sys.stdout.flush()
                    self.buf = ""
                return
            sys.stdout.write(self.buf[:idx] + "\n")
            sys.stdout.flush()
            self.buf = self.buf[idx + 1:]
            self.line_open = False

    def close(self):
        self.feed("")
        if self.buf:
            sys.stdout.write(self.buf)
            sys.stdout.flush()
            self.buf = ""
        if self.line_open:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self.line_open = False


SYSTEM_PROMPT = """你是本地命令执行助手，工作目录：{wd}

输出约定：
- 每轮只输出一条命令，以 >> 开头；write/edit 的多行块算一条。
- 不解释、不写思考过程、不用 Markdown 代码块。
- 命令失败就换做法，不要重复无效命令。

可用命令：
>> list <路径>                         列出目录内容
>> readrange <路径> [起-止]            读取文件片段，行号从 1 开始
>> readupload <路径>                   整文件上传给网页，只回传开头片段
>> write <路径> :: <内容>              覆盖写短内容，换行写 \\n
>> write <路径> <<EOF                  覆盖写多行，正文原样，EOF 单独一行
>> edit <路径> <<EOF                   精确修改一小段（SEARCH/REPLACE）
>> run [秒] :: <命令>                  执行 shell，默认 60 秒，最大 1800
>> done <最终答复>                     任务完成后收尾

示例：
>> list .
>> readrange a.txt 1-30
>> readupload agent.py
>> write b.txt :: hello\\nworld
>> write app.py <<EOF
import sys
print("hi")
EOF
>> edit app.py <<EOF
<<<<<<< SEARCH
print("hi")
=======
print("hello")
>>>>>>> REPLACE
EOF
>> run 600 :: pip install requests
>> done 已完成：新建了 b.txt

规则：
1. 先 list / readrange 看清再改，不要猜内容。
2. 改已有文件的一小段用 edit；SEARCH 必须照抄原文（含缩进），且在文件中唯一。
3. 新建或整体重写用 write；多行内容用 <<EOF，块内不要带 >> 前缀。
4. 要通读整份文件用 readupload，不要用 readrange 硬凑。
5. run 默认 60 秒；安装/下载/编译等慢命令写成 >> run 600 :: <命令>。
6. 超时被强杀时，如果是慢命令没跑完，加大秒数再跑一次。
7. 任务真正完成后才输出 >> done。"""

NUDGE = ("格式错误：只输出一条以 >> 开头的命令，"
         "可选 list / readrange / readupload / write / edit / run / done。"
         "不要解释，不要代码块。")

CMD_RE = re.compile(r"^\s*>>\s*([A-Za-z_]+)\s*(.*)$")
BLOCK_RE = re.compile(r"^(.*?)\s*<<\s*['\"]?([A-Za-z_]+)['\"]?\s*$")   # 路径 <<EOF
BLOCK_CMDS = ("write", "edit")
SEARCH_RE = re.compile(
    r"<<<<<<<[ \t]*SEARCH[ \t]*\n(.*?)\n=======[ \t]*\n(.*?)\n?>>>>>>>[ \t]*REPLACE", re.S)


class Block:
    """多行块参数：>> write <路径> <<EOF ... EOF。正文原样保留，不做 \\n 转义。"""
    __slots__ = ("path", "body")

    def __init__(self, path: str, body: str):
        self.path, self.body = path, body
DONE_RE = re.compile(r"^\s*done\b\s*(.*)$", re.IGNORECASE)   # 模型偶尔漏掉 >> 直接写 done


# ----------------------------------------------------------------------------
# 与网关通信
# ----------------------------------------------------------------------------

RETRY_HINTS = ("没有领取", "浏览器桥未连接", "上一轮对话还没结束")   # 这些错误说明任务没送到网页
RETRY_TIMES = 3
RETRY_WAIT = 5


def chat(messages, args, label=""):
    """网关报“桥没领取任务 / 桥未连接 / 上一轮没结束”时自动重试：
    这几种情况下消息根本没送进网页，网关也会回退同步状态，所以重发是安全的。
    其它错误（网页生成中途失败等）消息可能已送达，不自动重试，避免网页收到两遍。"""
    for attempt in range(RETRY_TIMES + 1):
        try:
            return _chat_once(messages, args, label)
        except RuntimeError as e:
            if attempt < RETRY_TIMES and any(h in str(e) for h in RETRY_HINTS):
                ev("WARN", "agent.retry",
                   f"网关暂不可用，{RETRY_WAIT}s 后重试（{attempt + 1}/{RETRY_TIMES}）",
                   tags=["agent", "retry"], attempt=attempt + 1,
                   retries=RETRY_TIMES, error=str(e))
                print(f"    │ 网关暂不可用（{e}），{RETRY_WAIT} 秒后重试"
                      f"（{attempt + 1}/{RETRY_TIMES}）", flush=True)
                time.sleep(RETRY_WAIT)
                continue
            raise


def _chat_once(messages, args, label=""):
    payload = {"model": args.model, "messages": messages, "stream": True}
    req = urllib.request.Request(
        args.base.rstrip("/") + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + args.key,
            "X-No-Role": "1",
            "Accept": "text/event-stream",
        },
    )
    parts = []
    printer = LivePrinter(label)
    carry = ""

    def show(text: str):
        """显示用：把网页输出里的字面 \\n 还原成换行（解析仍用原始文本）。"""
        nonlocal carry
        text = carry + text
        carry = ""
        if text.endswith("\\"):
            carry = "\\"
            text = text[:-1]
        if text:
            printer.feed(text.replace("\\n", "\n"))

    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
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
                err = obj.get("error")
                if err:
                    raise RuntimeError("网关返回错误：" + str(err.get("message") or err))
                notice = obj.get("ds_notice")
                if notice:
                    # 上下文压缩 / 开新对话的进度提示
                    print(f"    │ ⟳ {notice}", flush=True)
                delta = (obj.get("choices") or [{}])[0].get("delta") or {}
                text = delta.get("content")
                if text:
                    parts.append(text)
                    show(text)          # 网页吐一段就显示一段
    except urllib.error.HTTPError as e:
        try:
            info = json.loads(e.read().decode("utf-8", "replace"))
            msg = (info.get("error") or {}).get("message") or str(e)
        except Exception:
            msg = str(e)
        raise RuntimeError(f"网关返回 {e.code}：{msg}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"连不上网关 {args.base}：{e.reason}（先运行 start.bat）")
    except TimeoutError:
        raise RuntimeError("网关请求超时（网页端没有回传）")
    finally:
        if carry:
            printer.feed(carry)
            carry = ""
        printer.close()
    return "".join(parts).strip()


# ----------------------------------------------------------------------------
# 工具
# ----------------------------------------------------------------------------

def resolve(wd: str, path: str) -> str:
    path = path.strip().strip('"').strip("'")
    return path if os.path.isabs(path) else os.path.join(wd, path)


def tool_list(arg: str, wd: str) -> str:
    target = arg.strip() or "."
    p = resolve(wd, target)
    if not os.path.isdir(p):
        return f"不是目录：{target}"
    names = sorted(os.listdir(p))[:150]
    lines = []
    for name in names:
        fp = os.path.join(p, name)
        if os.path.isdir(fp):
            lines.append(name + "/")
        else:
            lines.append(f"{name}  {os.path.getsize(fp)}B")
    return "\n".join(lines) if lines else "（空目录）"


def tool_read(arg: str, wd: str) -> str:
    if not arg.strip():
        return "用法：readrange <路径> [起始行-结束行]"
    m = re.match(r"^(.*?)\s+(\d*-\d*)$", arg.strip())
    if m:
        path, rng = m.group(1).strip(), m.group(2)
    else:
        path, rng = arg.strip(), ""
    p = resolve(wd, path)
    if not os.path.isfile(p):
        return f"文件不存在：{path}"
    with open(p, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    total = len(lines)
    if total == 0:
        return f"{path}（空文件）"
    start, end = 1, total
    if "-" in rng:
        try:
            a, b = rng.split("-", 1)
            start = int(a) if a.strip() else 1
            end = int(b) if b.strip() else total
        except ValueError:
            return f"行号格式不对：{rng}（应该写成 10-30）"
    start = max(1, min(start, total or 1))
    end = max(start, min(end, total))
    seg = lines[start - 1:end][:MAX_READ_LINES]
    body = "".join(seg).rstrip("\n")
    return f"{path}（第 {start}-{start + len(seg) - 1} 行 / 共 {total} 行）\n{body}"


def tool_readupload(arg: str, wd: str):
    """整个文件走附件通道上传给网页，只回传开头片段，其余由网页自己读。"""
    if not arg.strip():
        return {"text": "用法：readupload <路径>"}
    path = arg.strip()
    p = resolve(wd, path)
    if not os.path.isfile(p):
        return {"text": f"文件不存在：{path}"}
    size = os.path.getsize(p)
    ext = os.path.splitext(path)[1].lower()
    if ext and ext not in TEXT_EXTS:
        return {"text": f"readupload 只支持文本文件，{path} 是 {ext}，请改用 readrange"}
    if size > MAX_UPLOAD_BYTES:
        return {"text": f"文件太大：{path}（{size}B，上限 {MAX_UPLOAD_BYTES}B），请改用 readrange"}
    with open(p, "rb") as f:
        raw = f.read()
    if not raw:
        return {"text": f"{path}（空文件）"}
    # 只解码开头一小段做片段，避免大文件整份解码占内存
    text = decode_output(raw[:4096])
    lines = text.splitlines() or [""]
    snip = "\n".join(lines[:SNIPPET_LINES])
    if len(snip) > 2000:
        snip = snip[:2000] + "…"
    name = os.path.basename(p)
    if not name.lower().endswith(".txt"):
        name += ".txt"              # 网页只稳定接收 txt 附件
    url = ("data:text/plain;name=" + urllib.parse.quote(name) +
           ";base64," + base64.b64encode(raw).decode("ascii"))
    return {"text": f"已上传 {path} → {name}（{size}B），开头片段：\n{snip}\n"
                    f"…（其余内容在附件 {name} 里）", "url": url}


def tool_write(arg, wd: str) -> str:
    if isinstance(arg, Block):
        path, content = arg.path, arg.body          # 块形式：正文原样写入
    else:
        if "::" not in arg:
            return "用法：write <路径> :: <内容>（换行写成 \\n），或多行块 write <路径> <<EOF"
        path, content = arg.split("::", 1)
        path = path.strip()
        content = content.lstrip(" ")
        content = content.replace("\\n", "\n").replace("\\t", "\t")
    if not path:
        return "缺少文件路径"
    p = resolve(wd, path)
    parent = os.path.dirname(p)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    return f"已写入 {path}（{len(content)} 字，{content.count(chr(10)) + 1} 行）"


def tool_edit(arg, wd: str) -> str:
    """SEARCH/REPLACE 精确修改：每个 SEARCH 必须在文件里恰好出现一次；任一块失败则整体不写。"""
    if not isinstance(arg, Block):
        return ("用法：\n>> edit <路径> <<EOF\n<<<<<<< SEARCH\n原文\n=======\n新内容\n"
                ">>>>>>> REPLACE\nEOF")
    p = resolve(wd, arg.path)
    if not os.path.isfile(p):
        return f"文件不存在：{arg.path}（新建文件请用 write）"
    blocks = SEARCH_RE.findall(arg.body)
    if not blocks:
        return "没有识别到 SEARCH/REPLACE 块，格式见 edit 的用法"
    try:
        with open(p, "rb") as f:
            raw = f.read().decode("utf-8")
    except UnicodeDecodeError:
        return f"{arg.path} 不是 UTF-8 编码，edit 不支持；请用 write 整体重写"
    crlf = "\r\n" in raw
    text = raw.replace("\r\n", "\n")          # 统一按 \n 匹配，写回时恢复原换行
    for n, (old, new) in enumerate(blocks, 1):
        if not old.strip():
            return f"第 {n} 个块的 SEARCH 为空"
        cnt = text.count(old)
        if cnt == 0:
            return (f"第 {n} 个块在 {arg.path} 里没找到 SEARCH 原文，未修改任何内容。"
                    f"请先 readrange 核对原文，缩进和标点要完全一致")
        if cnt > 1:
            return (f"第 {n} 个块的 SEARCH 在 {arg.path} 里出现了 {cnt} 次，未修改任何内容。"
                    f"请多带几行上下文让它唯一")
        i = text.index(old)
        end = i + len(old)
        # REPLACE 为空且 SEARCH 是整行：连行尾换行一起删，不留空行
        if new == "" and (i == 0 or text[i - 1] == "\n") and text[end:end + 1] == "\n":
            end += 1
        text = text[:i] + new + text[end:]
    out = text.replace("\n", "\r\n") if crlf else text
    with open(p, "wb") as f:
        f.write(out.encode("utf-8"))
    return f"已修改 {arg.path}（{len(blocks)} 处替换）"


def decode_output(raw) -> str:
    """cmd 是 GBK，python 程序多为 UTF-8，两种都试一遍。"""
    if not raw:
        return ""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def kill_tree(pid: int):
    """超时/中断时杀掉整棵进程树；Windows 用 taskkill，类 Unix 用进程组。"""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=10)
        except Exception:
            pass
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except Exception:
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass


def tool_run(arg: str, wd: str) -> str:
    """执行命令，边跑边输出。

    超时默认 RUN_TIMEOUT，模型可以写 run <秒> :: <命令> 自己定（最大 RUN_TIMEOUT_MAX），
    安装/下载这类慢命令就靠它给足时间。

    重点防卡死：
    - stdin 接 NUL，bat 里的 pause / set /p 立刻拿到 EOF，不会停住等人
    - 独立超时后 taskkill /T 杀整棵进程树，避免子进程占着输出管道导致读不返回
    - CREATE_NO_WINDOW，bat 里的 cls 不会清掉 CLI 自己的屏幕
    - 用后台线程逐行读取，主线程只等截止时间，命令不吐字也不会僵住
    """
    if not arg.strip():
        return "用法：run <命令>，慢命令用 run <秒> :: <命令>"

    timeout, cmd = RUN_TIMEOUT, arg.strip()
    # 只有开头确实是「秒数 :: 」才当成超时前缀，避免误伤命令里的 ::
    m = re.match(r"^(\d+)\s*s?\s*::\s*(.*)$", arg, re.S)
    if m:
        timeout = max(1, min(int(m.group(1)), RUN_TIMEOUT_MAX))
        cmd = m.group(2).strip()
    if not cmd:
        return "用法：run <秒> :: <命令>"
    if timeout != RUN_TIMEOUT:
        print(f"    │ 超时 {timeout}s", flush=True)

    try:
        extra = {"start_new_session": True} if os.name != "nt" else {}
        p = subprocess.Popen(
            cmd, shell=True, cwd=wd, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            **extra,
        )
    except Exception as e:
        return f"启动失败：{e}"

    lines, shown = [], 0
    overflow = False

    def reader():
        nonlocal shown, overflow
        try:
            for raw in iter(p.stdout.readline, b""):
                text = decode_output(raw).rstrip("\r\n")
                lines.append(text)
                if len(lines) > MAX_RUN_LINES:
                    overflow = True
                    print(f"    │ …（输出超过 {MAX_RUN_LINES} 行，判定跑飞，终止命令）", flush=True)
                    kill_tree(p.pid)
                    break
                if shown < MAX_SHOW_LINES:
                    print("    │ " + text[:300], flush=True)
                    shown += 1
                    if shown == MAX_SHOW_LINES:
                        print("    │ …（输出过多，后续只回传给模型，不再显示）", flush=True)
        except Exception:
            pass

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    try:
        p.wait(timeout=timeout)
        code = str(p.returncode)
    except subprocess.TimeoutExpired:
        kill_tree(p.pid)
        try:
            p.wait(timeout=3)
        except Exception:
            pass
        code = (f"超时（{timeout}s，已强杀进程树）；如果是没跑完的安装/下载，"
                f"用 run {min(timeout * 4, RUN_TIMEOUT_MAX)} :: <命令> 再跑一次")
    except KeyboardInterrupt:
        kill_tree(p.pid)        # Ctrl+C 中止时连子进程一起杀掉
        raise
    th.join(timeout=3)
    if overflow:
        code = f"输出超过 {MAX_RUN_LINES} 行，已终止命令"
    try:
        p.stdout.close()
    except Exception:
        pass

    text = "\n".join(lines).strip()
    if len(text) > MAX_STEP_REPORT:
        text = text[:MAX_STEP_REPORT] + f"\n…（输出过长，已截断，原 {len(text)} 字）"
    return f"退出码 {code}\n{text if text else '(无输出)'}"


TOOLS = {"list": tool_list, "read": tool_read, "readrange": tool_read,
         "readupload": tool_readupload, "write": tool_write, "edit": tool_edit,
         "run": tool_run}


def confirm(kind: str, preview: str, args) -> bool:
    one = preview.replace("\n", "⏎ ")
    if len(one) > 120:
        one = one[:120] + "…"
    if args.auto:
        print(f"    │ 自动批准 {kind}: {one}", flush=True)
        return True
    try:
        ans = input(f"    │ 执行 {kind}: {one}\n    │ [y=本次 / a=之后全部自动批准 / N=拒绝] ").strip().lower()
    except EOFError:
        return False
    if ans in ("a", "always"):
        args.auto = True
        print("    │ 已开启自动批准：后续 write / run 不再询问", flush=True)
        return True
    return ans in ("y", "yes")


# ----------------------------------------------------------------------------
# 主循环
# ----------------------------------------------------------------------------

def parse_commands(reply: str):
    out = []
    lines = reply.splitlines()
    i = 0
    while i < len(lines):
        m = CMD_RE.match(lines[i])
        i += 1
        if not m:
            continue
        cmd, arg = m.group(1).lower(), m.group(2).strip()
        bm = BLOCK_RE.match(arg) if cmd in BLOCK_CMDS else None
        if bm and bm.group(1).strip():
            # 多行块：吃到单独一行的结束符为止；块里哪怕有 >> 开头的行也属于正文。
            # 模型漏写结束符时，取到回复末尾。
            delim, body = bm.group(2), []
            while i < len(lines) and lines[i].strip() != delim:
                body.append(lines[i])
                i += 1
            i += 1                      # 跳过结束符
            text = "\n".join(body)
            if cmd == "write" and text:
                text += "\n"
            out.append((cmd, Block(bm.group(1).strip().strip('"').strip("'"), text)))
        else:
            out.append((cmd, arg))
    if not out:
        for line in reply.splitlines():
            m = DONE_RE.match(line)
            if m:
                return [("done", m.group(1).strip())]
    return out


def run_task(task: str, args) -> int:
    wd = os.path.abspath(args.workdir)
    ev("INFO", "agent.task", task[:160], tags=["agent", "task"],
       workdir=wd, steps=args.steps, auto=bool(args.auto),
       chars=len(task), base=args.base)
    # 只保留 user 侧消息：模型的回复已经在网页对话里了，
    # 再塞回 messages 会被当成新的一轮重新发给网页，越堆越乱
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT.format(wd=wd)},
        {"role": "user", "content": task + "\n\n[现在输出一条 >> 命令，不要解释]"},
    ]
    bad = 0

    try:
        for step in range(1, args.steps + 1):
            try:
                reply = chat(messages, args, label=f"[{step}] ")
            except RuntimeError as e:
                ev("ERROR", "agent.error", str(e), tags=["agent", "error"],
                   step=step, error=str(e))
                print(f"    │ {e}", flush=True)
                return 1
            cmds = parse_commands(reply)
            ev("DEBUG", "agent.step", f"第 {step} 步，收到 {len(cmds)} 条命令",
               tags=["agent", "step"], step=step, commands=len(cmds),
               reply_chars=len(reply), preview=reply[:160])

            if not cmds:
                bad += 1
                ev("WARN", "agent.no_command", f"没有识别到命令（{bad}/3）",
                   tags=["agent", "error"], step=step, bad=bad,
                   preview=reply[:160])
                print(f"    │ 没有识别到命令（{bad}/3）", flush=True)
                if bad >= 3:
                    print("    │ 模型连续 3 轮没有输出命令，按最终答复结束", flush=True)
                    ev("WARN", "agent.abort", "连续 3 轮没有命令，结束任务",
                       tags=["agent"], steps=step)
                    return 0
                messages.append({"role": "user", "content": NUDGE})
                continue

            bad = 0
            cmd, arg = cmds[0]
            extra = len(cmds) - 1
            if extra:
                print(f"    │ 另有 {extra} 条命令未执行，已提示下一轮单独发", flush=True)

            if cmd == "done":
                ev("INFO", "agent.done", str(arg)[:160], tags=["agent", "done"],
                   steps=step, answer=str(arg)[:500])
                print(f"    │ 完成，共 {step} 步", flush=True)
                return 0

            if cmd not in TOOLS:
                ev("WARN", "agent.unknown_command", cmd, tags=["agent", "error"],
                   step=step, command=cmd)
                print("    │ 未知命令，已要求重来", flush=True)
                messages.append({"role": "user",
                                 "content": f"没有 {cmd} 这个命令，可选 list/readrange/readupload/write/edit/run/done。只输出一条 >> 命令。"})
                continue

            shown = arg
            if isinstance(arg, Block):
                shown = (f"{arg.path} ⟵ 多行块 {len(arg.body)} 字 / "
                         f"{arg.body.count(chr(10)) + 1} 行")
            if cmd == "run":
                m = re.match(r"^(\d+)\s*s?\s*::\s*(.*)$", arg, re.S)
                if m:
                    shown = f"超时 {m.group(1)}s | {m.group(2).strip()}"

            ev("INFO", "agent.command", str(shown)[:200],
               tags=["agent", "command"], step=step, command=cmd,
               preview=str(shown)[:300], chars=len(str(shown)))

            if cmd in ("write", "edit", "run") and not confirm(cmd, shown, args):
                ev("WARN", "agent.denied", "用户拒绝执行", tags=["agent", "command"],
                   step=step, command=cmd)
                print("    │ 已取消，告知模型换个做法", flush=True)
                messages.append({"role": "user",
                                 "content": "用户拒绝了这条命令。请换一种不需要该操作的做法，只输出一条 >> 命令。"})
                continue

            try:
                result = TOOLS[cmd](arg, wd)
            except Exception as e:
                result = f"执行失败：{type(e).__name__}: {e}"
                ev("ERROR", "agent.tool_error", result, tags=["agent", "error"],
                   step=step, command=cmd, error=result)

            attachment = None
            if isinstance(result, dict):
                attachment = result.get("url")
                result = result.get("text") or ""

            preview = result.replace("\n", " ⏎ ")
            print("    │ " + (preview[:140] + "…" if len(preview) > 140 else preview), flush=True)
            ev("INFO", "agent.result", preview[:160],
               tags=["agent", "tool", "result"], step=step, command=cmd,
               chars=len(result), attachment=bool(attachment),
               preview=preview[:300])

            report = result if len(result) <= MAX_STEP_REPORT else \
                result[:MAX_STEP_REPORT] + f"\n…（已截断，原文 {len(result)} 字）"
            if extra:
                report += f"\n（一次只执行了一条命令，另外 {extra} 条没执行，请下一轮单独发）"
            if attachment:
                # readupload：正文 + 附件一起下发，网页收到文件后自己通读
                messages.append({"role": "user", "content": [
                    {"type": "text", "text": f"【工具输出 {cmd}】\n{report}"},
                    {"type": "image_url", "image_url": {"url": attachment}},
                ]})
            else:
                messages.append({"role": "user", "content": f"【工具输出 {cmd}】\n{report}"})
    except KeyboardInterrupt:
        ev("WARN", "agent.interrupt", "用户中止任务", tags=["agent"])
        print("\n    │ 已中止本轮（Ctrl+C），可继续输入新任务", flush=True)
        return 2

    ev("WARN", "agent.max_steps", f"达到最大步数 {args.steps}", tags=["agent"],
       steps=args.steps, max_steps=args.steps)
    print(f"\n    │ 达到最大步数 {args.steps}，任务未收尾。", flush=True)
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="DeepSeek Web 手搓 Agent（单行命令协议）")
    ap.add_argument("task", nargs="?", help="要做的事；不填则进交互模式")
    ap.add_argument("--workdir", default=HERE, help="工作目录，默认 agent.py 所在的 workspace")
    ap.add_argument("--steps", type=int, default=12, help="最大步数，默认 12")
    ap.add_argument("--base", default=BASE, help="网关地址，默认 %(default)s")
    ap.add_argument("--key", default=KEY, help="网关 Key，默认 %(default)s")
    ap.add_argument("--model", default=MODEL, help="模型名，默认 %(default)s")
    ap.add_argument("--auto", action="store_true",
                    help="自动批准所有 write/run（执行中按 a 也能开启）")
    args = ap.parse_args()

    wd = os.path.abspath(args.workdir)
    print(f"网关 {args.base} | 工作目录 {wd} | 最多 {args.steps} 步 | "
          f"{'全自动批准' if args.auto else '写/执行需确认（执行时按 a 可开自动批准）'}", flush=True)

    if args.task:
        return run_task(args.task, args)

    print("交互模式：输入任务回车执行，Ctrl+C 中止当前任务，/exit 退出")
    while True:
        try:
            task = input("\n> ").strip()
        except EOFError:
            print()
            return 0
        except KeyboardInterrupt:
            print("\n（已取消输入，/exit 退出）")
            continue
        if not task:
            continue
        if task.lower() in ("/exit", "/quit", "exit", "quit"):
            return 0
        try:
            rc = run_task(task, args)
        except RuntimeError as e:
            print(f"    │ 中断：{e}", flush=True)
            continue
        if rc == 2:
            print("    │ 本轮已中止，可输入新任务", flush=True)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已停止")
        sys.exit(130)
