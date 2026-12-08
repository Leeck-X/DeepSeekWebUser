#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DeepSeek Web -> OpenAI 兼容网关（极简版）

只做三件事：
  1. 把 chat.deepseek.com 的对话包装成 OpenAI 兼容接口（流式 / 非流式）
  2. 首次对话用附件上传一个角色设定 txt（roleplay_prompt.txt 或目录里最新的 .txt）
  3. 上下文接近上限时，自动让网页写交接摘要 → 开新对话 → 灌入摘要后继续
     （环境变量 DS_CTX_TRIGGER / DS_CTX_AUTO / DS_SUMMARY_MAX 可调）
  4. 模拟 OpenAI function calling：请求带 tools 时，把工具定义作为附件交给网页，
     并把网页回复里的 <tool_call>{...}</tool_call> 转成标准 tool_calls

用法：
  python server.py
  set DS_WEB_PORT=8788
  set DS_WEB_KEY=sk-yourkey

客户端配置：
  Base URL: http://127.0.0.1:8788/v1
  API Key : sk-webds
  Model   : deepseek-web
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import re
import signal
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import dslog

VERSION = "0.9.2"
HOST = os.environ.get("DS_WEB_HOST", "127.0.0.1")
PORT = int(os.environ.get("DS_WEB_PORT", "8788"))
API_KEY = os.environ.get("DS_WEB_KEY", "sk-webds")

TOTAL_TIMEOUT = 300.0      # 单轮最长等待
PICK_TIMEOUT = float(os.environ.get("DS_PICK_TIMEOUT", "20"))   # 脚本多久没来领任务就返回 204
MAX_PROMPT_CHARS = 6000    # 单条输入上限，防止网页输入框卡死

MODELS = ["deepseek-web", "deepseek-chat"]

# 上下文压缩：网页对话的估算 token 数（含设定、摘要附件、所有收发内容）
# 达到 CTX_TRIGGER 就先压缩再开新对话。网页版上限约 128K，估算有误差，默认留足余量。
CTX_TRIGGER = int(os.environ.get("DS_CTX_TRIGGER", "90000"))
CTX_AUTO = os.environ.get("DS_CTX_AUTO", "1").strip().lower() not in ("0", "false", "no", "off")
SUMMARY_MAX_CHARS = int(os.environ.get("DS_SUMMARY_MAX", "8000"))   # 摘要附件长度上限
SUMMARY_ASK_CHARS = max(500, SUMMARY_MAX_CHARS * 3 // 4)            # 要求网页写多长

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(HERE, "server.log")
SUMMARY_FILE = os.path.join(HERE, "last_summary.txt")   # 最近一次交接摘要，便于检查
_LOG_LOCK = threading.Lock()

STARTED = time.time()
STATS = {"requests": 0, "ok": 0, "errors": 0, "jobs": 0, "picked": 0,
         "chunks": 0, "replays": 0, "compactions": 0, "controls": 0,
         "cancels": 0}
STATS_LOCK = threading.Lock()


def bump(key: str, n: int = 1) -> None:
    with STATS_LOCK:
        STATS[key] = STATS.get(key, 0) + n


def log(msg: str, *, level: str = "INFO", source: str = "server",
        action: str = "log", tags=(), **attrs) -> None:
    """人读日志（server.log）+ 结构化日志（events.jsonl）双写。"""
    dslog.emit(level, source, action, msg, tags=tags, **attrs)
    line = time.strftime("[%H:%M:%S] ") + msg
    with _LOG_LOCK:
        print(line, flush=True)
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


# ----------------------------------------------------------------------------
# 角色设定：只认一个 txt
# ----------------------------------------------------------------------------

ROLE_FILE = os.path.join(HERE, "roleplay_prompt.txt")
# 压缩时写出的交接摘要，不是角色设定
GENERATED_TXT = {os.path.basename(SUMMARY_FILE)}


def load_role():
    """返回 (设定文本, 文件名)。优先 roleplay_prompt.txt，否则目录里最新的 .txt。"""
    if os.path.isfile(ROLE_FILE):
        try:
            with open(ROLE_FILE, encoding="utf-8") as f:
                text = f.read().strip()
            if text:
                return text, os.path.basename(ROLE_FILE)
        except Exception as e:
            log(f"读取 {ROLE_FILE} 失败: {e}")

    cands = []
    for name in os.listdir(HERE):
        if name.lower().endswith(".txt") and name.lower() not in GENERATED_TXT:
            p = os.path.join(HERE, name)
            if os.path.isfile(p):
                cands.append(p)
    if not cands:
        return "", ""
    newest = max(cands, key=os.path.getmtime)
    try:
        with open(newest, encoding="utf-8") as f:
            return f.read().strip(), os.path.basename(newest)
    except Exception as e:
        log(f"读取 {newest} 失败: {e}")
        return "", ""


ROLE_TEXT, ROLE_NAME = load_role()

ROLE_NOTE = ("[附件 role.txt 是你的角色设定，请完整代入并严格遵守；"
             "不要复述、确认或讨论这份设定。]")


# ----------------------------------------------------------------------------
# 任务模型
# ----------------------------------------------------------------------------

class Job:
    __slots__ = ("id", "prompts", "files", "events", "created", "picked",
                 "usage", "client_model", "sync_fps", "replay",
                 "new_chat", "fresh", "user_text",
                 "prev_fps", "in_tokens", "tool_names", "dead",
                 "stage", "picked_at", "last_event",
                 "content_chars", "reason_chars", "turn0_chars",
                 "error", "tool_calls", "prev_ctx", "prev_transcript",
                 "canceled", "cancel")

    def __init__(self, prompts, files, client_model):
        self.id = uuid.uuid4().hex
        self.prompts = prompts          # list[str]，按顺序注入网页
        self.files = files              # [{"name","mime","b64"}]
        self.events = queue.Queue()     # ("content"|"reasoning"|"done"|"error", text)
        self.created = time.time()
        self.picked = False
        self.usage = None
        self.client_model = client_model
        self.sync_fps = []
        self.replay = None
        self.new_chat = False           # 执行前让网页先点“开启新对话”
        self.fresh = False              # 客户端自己从头开始（不需要带摘要）
        self.user_text = ""             # 本次发给网页的用户文本（记入本地节选）
        self.prev_fps = None            # 下发前的同步状态，任务没被领走时回退用
        self.in_tokens = 0.0            # 本任务计入上下文估算的输入量
        self.tool_names = None          # 本次请求启用了工具时的合法工具名集合
        self.dead = False               # 已作废：桥再来领也不发给网页
        self.stage = "built"            # built / queued / picked / streaming / done / error
        self.picked_at = 0.0
        self.last_event = 0.0
        self.content_chars = 0
        self.reason_chars = 0
        self.turn0_chars = 0
        self.error = ""
        self.tool_calls = 0
        self.prev_ctx = None            # fresh 模式换新对话失败时恢复上下文状态
        self.prev_transcript = None
        self.canceled = False           # 已被取消：桥不再执行，客户端尽快结束
        self.cancel = threading.Event() # 取消信号，/bridge/cancel 长轮询等它


WAITING: "queue.Queue[Job]" = queue.Queue()
RUN_LOCK = threading.Lock()          # 网页里同时只跑一轮

TURN = {"injected": False}           # 本次新对话是否已上传设定
TURN_LOCK = threading.Lock()

STATUS = {"last_poll": 0.0}
STATUS_LOCK = threading.Lock()


def touch_bridge() -> None:
    """任何桥请求都算“桥还活着”，长时间生成时不会被误判为掉线。"""
    with STATUS_LOCK:
        STATUS["last_poll"] = time.time()

SYNC = {"fps": []}                   # 已同步到网页的消息指纹
SYNC_LOCK = threading.Lock()

LAST = {"message": None}             # 上一次结果，客户端重复提交时直接复用
LAST_LOCK = threading.Lock()


# 当前网页对话的上下文估算。注意它跟踪的是“网页里真实的对话”，
# 客户端重新从头开始（k==0）并不会让网页上下文变小，所以只在重置/换新对话时清零。
CTX = {"tokens": 0.0, "rollovers": 0, "last_sys": "", "last_no_role": False,
       "real_usage": None, "last_rollover": 0.0}
CTX_LOCK = threading.Lock()

TRANSCRIPT = []                      # [(谁, 文本)]，网页摘要失败时的本地兜底
TRANSCRIPT_LOCK = threading.Lock()

TOOLS = {"sig": None, "names": []}                # 已经交给当前网页对话的工具定义指纹
TOOLS_LOCK = threading.Lock()

RUNTIME = {"last_job": None}         # 最近结束的任务摘要，供状态面板显示
RUNTIME_LOCK = threading.Lock()


def _msg_fingerprint(m: dict) -> str:
    payload = {
        "role": m.get("role"),
        "content": m.get("content"),
        "tool_calls": m.get("tool_calls"),
        "tool_call_id": m.get("tool_call_id"),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def commit_sync(job: Job) -> None:
    with SYNC_LOCK:
        job.prev_fps = list(SYNC["fps"])
        SYNC["fps"] = list(job.sync_fps)


def rollback_unpicked(job: Job) -> None:
    """任务根本没被网页领走就失败了（桥掉线、超时）：
    把同步状态、上下文估算、设定/工具标记都退回去，并作废这个任务，
    这样客户端重试时消息会原样重发，而不是被当成“没有新消息”或命中旧回复缓存。
    已经被网页领走的任务不回退（消息可能已经发出去了，重发会让网页收到两遍）。"""
    if job.picked or job.prev_fps is None:
        return
    job.dead = True
    job.stage = "error"
    with SYNC_LOCK:
        SYNC["fps"] = list(job.prev_fps)
    with CTX_LOCK:
        if job.prev_ctx is not None:
            CTX.update(job.prev_ctx)      # fresh 模式还没来得及换新对话，恢复旧上下文
        else:
            CTX["tokens"] = max(0.0, CTX["tokens"] - job.in_tokens)
    if job.prev_transcript is not None:
        with TRANSCRIPT_LOCK:
            TRANSCRIPT[:] = job.prev_transcript
    if any(f.get("name") == "role.txt" for f in job.files):
        with TURN_LOCK:
            TURN["injected"] = False
    with TOOLS_LOCK:
        TOOLS["sig"] = None
        TOOLS["names"] = []
    log(f"    任务 {job.id[:8]} 没有被网页领取，已回退同步状态；客户端重试会原样重发",
        level="WARN", source="gateway", action="job.rollback", tags=["job", "retry"],
        job=job.id[:8])


def cancel_job(job: Job, reason: str = "已取消", by: str = "panel") -> bool:
    """取消一个任务：立即唤醒服务端等待，并让桥通过 /bridge/cancel 收到信号。

    返回是否真的执行了取消（任务已取消 / 刚好已结束时返回 False，
    避免“选中任务的瞬间任务完成”把结果改写成已取消）。"""
    if job.canceled:
        return False
    if job.stage in ("done", "error"):
        log(f"任务 {job.id[:8]} 已是 {job.stage}，无需取消", level="INFO",
            source="gateway", action="job.cancel_skip", tags=["job", "cancel"],
            job=job.id[:8], stage=job.stage)
        return False
    picked = job.picked
    rollback_unpicked(job)          # 还没被领取时，把同步状态退回去
    job.canceled = True
    job.dead = True
    job.error = reason
    job.stage = "canceled"
    job.cancel.set()
    job.events.put(("error", reason))
    bump("cancels")
    log(f"取消任务 {job.id[:8]}（{by}）：{reason}", level="WARN",
        source="panel" if by == "panel" else "gateway",
        action="job.cancel", tags=["job", "cancel"],
        job=job.id[:8], by=by, reason=reason, picked=picked)
    return True


def _pick_cancel_target():
    """优先取消正在执行的任务，其次是最新排队的任务。"""
    with JOBS_LOCK:
        jobs = sorted(JOBS.values(), key=lambda j: j.created, reverse=True)
    for j in jobs:
        if not j.canceled and j.stage in ("picked", "streaming"):
            return j
    for j in jobs:
        if not j.canceled and j.stage == "queued":
            return j
    return None


def reset_all() -> None:
    with SYNC_LOCK:
        SYNC["fps"] = []
    with LAST_LOCK:
        LAST["message"] = None
    with TURN_LOCK:
        TURN["injected"] = False
    with CTX_LOCK:
        CTX["tokens"] = 0.0
        CTX["real_usage"] = None
    with TRANSCRIPT_LOCK:
        del TRANSCRIPT[:]
    with TOOLS_LOCK:
        TOOLS["sig"] = None
        TOOLS["names"] = []
    with RUNTIME_LOCK:
        RUNTIME["last_job"] = None


# ----------------------------------------------------------------------------
# 内容处理
# ----------------------------------------------------------------------------

REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


def _clean_user_text(text: str) -> str:
    """客户端每次注入的 <system-reminder> 没必要进网页对话。"""
    if not text:
        return text
    return re.sub(r"\n{3,}", "\n\n", REMINDER_RE.sub("", text)).strip()


def _text_of(m: dict):
    """把 content 拆成 (文本, 附件列表)。"""
    content = m.get("content")
    if content is None:
        return "", []
    if isinstance(content, str):
        return content, []

    texts, files = [], []
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            texts.append(part.get("text") or "")
        elif part.get("type") == "image_url":
            url = ((part.get("image_url") or {}).get("url") or "")
            f = _file_from_data_url(url)
            if f:
                files.append(f)
    return "\n".join(t for t in texts if t), files


def _file_from_data_url(url: str):
    m = re.match(r"data:(.+?);base64,(.*)", url, re.S)
    if not m:
        return None
    meta, b64 = m.group(1), m.group(2)
    params = meta.split(";")
    mime = params[0] or "application/octet-stream"
    name = ""
    for p in params[1:]:
        if p.startswith("name="):
            name = urllib.parse.unquote(p[5:])
    ext = mime.split("/")[-1].split("+")[0] or "bin"
    return {"name": name or f"image.{ext}", "mime": mime, "b64": b64}


def _render_delta(msgs, names=None) -> str:
    parts = []
    for m in msgs:
        text, _ = _text_of(m)
        text = (text or "").strip()
        role = m.get("role")
        if role in ("tool", "function"):
            # 工具结果：标上是哪个工具的，网页才知道这是它刚才那次调用的返回
            nm = (names or {}).get(m.get("tool_call_id")) or m.get("name") or "tool"
            parts.append(f"【工具结果 {nm}】\n{text or '(无输出)'}")
            continue
        if not text:
            continue
        if role == "user":
            text = _clean_user_text(text)
        if text:
            parts.append(text)
    return "\n\n".join(parts).strip()


# ----------------------------------------------------------------------------
# 构造任务：首轮上传设定，之后只发新增内容
# ----------------------------------------------------------------------------

def build_job(body: dict, no_role: bool = False) -> Job:
    msgs = body.get("messages") or []
    model = str(body.get("model") or MODELS[0])
    fps = [_msg_fingerprint(m) for m in msgs]

    with SYNC_LOCK:
        known = list(SYNC["fps"])

    k = 0
    for i in range(min(len(known), len(fps))):
        if known[i] != fps[i]:
            break
        k = i + 1

    fresh = (k == 0 and bool(known))
    if k == 0 and known:
        # 客户端从头开始，视为新对话
        with TURN_LOCK:
            TURN["injected"] = False

    files, prompts = [], []

    with TURN_LOCK:
        if k == 0 and ROLE_TEXT and not TURN["injected"] and not no_role:
            files.append({
                "name": "role.txt",
                "mime": "text/plain",
                "b64": base64.b64encode(ROLE_TEXT.encode("utf-8")).decode("ascii"),
            })
            prompts.append(ROLE_NOTE)
            TURN["injected"] = True
            log(f"    附带设定 {ROLE_NAME}（{len(ROLE_TEXT)} 字）",
                source="gateway", action="role.attach", tags=["role", "job"],
                file=ROLE_NAME, chars=len(ROLE_TEXT))

    delta = msgs[k:]
    if k > 0:
        # 增量请求只灌入新内容：assistant 的回复本来就是网页自己产出的，
        # 客户端再带回来会让网页重复上一轮的答案。
        delta = [m for m in delta if m.get("role") != "assistant"]
    names = {}
    for m in msgs:
        for tc in (m.get("tool_calls") or []):
            try:
                names[tc.get("id")] = tc["function"]["name"]
            except Exception:
                pass
    text = _render_delta(delta, names)
    if text:
        if len(text) > MAX_PROMPT_CHARS:
            log(f"    提示过长 {len(text)} 字，截断到 {MAX_PROMPT_CHARS}",
                level="WARN", source="gateway", action="prompt.truncate",
                tags=["job", "prompt"], original=len(text), limit=MAX_PROMPT_CHARS)
            text = text[:MAX_PROMPT_CHARS] + "\n[内容过长，已截断]"
        prompts.append(text)

    for m in delta:
        _, fs = _text_of(m)
        files.extend(fs)

    if not prompts and files:
        # 只发了图片/附件、没有文字：给网页一个最小提示，不能当成空请求
        text = "[附件]"
        prompts.append("[用户没有输入文字，只发送了附件；请根据附件继续。]")

    with LAST_LOCK:
        last_message = dict(LAST["message"]) if LAST["message"] else None
    if not prompts and last_message and msgs:
        job = Job([], [], model)
        job.sync_fps = fps
        job.replay = last_message
        job.stage = "replay"
        return job

    if not prompts:
        raise ValueError("没有新的消息需要发送（客户端重复提交了上一轮请求）")

    log(f"    发往网页 {len(prompts)} 段，末段 {len(prompts[-1])} 字: "
        f"{prompts[-1][:160]!r}",
        source="gateway", action="job.build", tags=["job"],
        model=model, prompts=len(prompts), files=len(files),
        chars=sum(len(p) for p in prompts), fresh=fresh,
        preview=prompts[-1][:160])

    job = Job(prompts, files, model)
    job.sync_fps = fps
    job.fresh = fresh
    job.user_text = text
    job.stage = "built"
    return job


# ----------------------------------------------------------------------------
# 消费网页回传
# ----------------------------------------------------------------------------

def consume(job: Job):
    """生成 (kind, text)，正常结束时 return。"""
    start = time.time()
    while True:
        if not job.picked and time.time() - start > PICK_TIMEOUT:
            raise RuntimeError("浏览器桥没有领取任务。请确认网页已打开、"
                               "油猴面板已点“启动”、端口一致。")
        if time.time() - start > TOTAL_TIMEOUT:
            raise RuntimeError(f"网页超过 {int(TOTAL_TIMEOUT)} 秒没有回传，已中断。")
        try:
            kind, text = job.events.get(timeout=0.5)
        except queue.Empty:
            continue
        job.last_event = time.time()
        if kind == "done":
            return
        if kind == "error":
            raise RuntimeError(text or "网页生成失败")
        yield kind, text


# ----------------------------------------------------------------------------
# 上下文压缩：接近上限 → 网页写交接摘要 → 自动开新对话 → 灌入摘要后继续
# ----------------------------------------------------------------------------

SUMMARY_PROMPT = (
    "[系统指令·上下文压缩] 当前对话即将超出长度，需要换到新对话继续。\n"
    "请把到目前为止的全部对话压缩成一份“交接摘要”，只输出摘要正文，"
    "不要寒暄、解释或代码块外壳。\n"
    "必须保留：\n"
    "1. 用户的目标、偏好和明确约束；\n"
    "2. 已确定的结论、决定和约定；\n"
    "3. 文件名、路径、命令、关键数值及其当前状态；\n"
    "4. 已完成与未完成的事，以及最近一个还没处理完的要求；\n"
    "5. 角色扮演：场景、人物关系、称呼、情绪和未完结的情节线；\n"
    "6. 执行任务：目标、已执行命令与结果、文件改动、进度和下一步。\n"
    "若已有旧摘要，把仍有效的内容合并进来。按重要性排序，删掉寒暄和重复，"
    "总长不超过 {limit} 字。现在直接输出摘要："
)

HANDOFF_NOTE = ("[这是同一场对话的延续：上一个对话因上下文过长已被压缩。"
                "附件 context_summary.txt 是此前对话的交接摘要，请把它当作你自己的记忆，"
                "无缝接续；不要复述、确认或讨论这份摘要，也不要提“换了新对话”。"
                "本条只需极简短地回应，不用展开。]")

_CJK_RE = re.compile(r"[\u2e80-\u9fff\uac00-\ud7af\uff00-\uffef]")


def est_tokens(text: str) -> float:
    """粗估 token：中日韩字符约 0.7 token/字，其余约 3.5 字符/token。偏保守。"""
    if not text:
        return 0.0
    cjk = len(_CJK_RE.findall(text))
    return cjk * 0.7 + (len(text) - cjk) / 3.5


def est_files(files) -> float:
    total = 0.0
    for f in files or []:
        mime = str(f.get("mime") or "")
        b64 = f.get("b64") or ""
        if mime.startswith("text/"):
            try:
                total += est_tokens(base64.b64decode(b64).decode("utf-8", "replace"))
            except Exception:
                total += len(b64) * 0.75 / 3.5
        else:
            total += 1000.0             # 图片等：给个固定估值
    return total


def ctx_add(n: float) -> None:
    with CTX_LOCK:
        CTX["tokens"] += max(0.0, n)


def tx_add(who: str, text: str) -> None:
    text = (text or "").strip()
    if not text:
        return
    with TRANSCRIPT_LOCK:
        TRANSCRIPT.append((who, text[:800]))
        if len(TRANSCRIPT) > 60:
            del TRANSCRIPT[:-60]


def ctx_status() -> dict:
    with CTX_LOCK:
        d = dict(CTX)
    d["tokens"] = int(d["tokens"])
    d["trigger"] = CTX_TRIGGER
    d["auto"] = CTX_AUTO
    d["percent"] = round(100.0 * d["tokens"] / CTX_TRIGGER, 1) if CTX_TRIGGER else 0
    d.pop("last_sys", None)
    return d


def ctx_decide(job: Job):
    """返回 None（不用压缩）/ "compress"（带摘要换新对话）/ "fresh"（客户端本就是新话题，只换新对话）。"""
    if not CTX_AUTO or job.replay or not job.prompts:
        return None
    incoming = sum(est_tokens(p) for p in job.prompts) + est_files(job.files)
    with CTX_LOCK:
        cur = CTX["tokens"]
    # 当前对话本来就很短（例如一条超长消息塞进空对话），换对话没有意义
    if cur < 0.25 * CTX_TRIGGER or cur + incoming < CTX_TRIGGER:
        return None
    return "fresh" if job.fresh else "compress"


def ctx_account_in(job: Job) -> None:
    job.in_tokens = sum(est_tokens(p) for p in job.prompts) + est_files(job.files)
    ctx_add(job.in_tokens)
    tx_add("用户", job.user_text)


def ctx_usage(out_text: str) -> dict:
    """OpenAI 风格的 usage（估算值）：prompt = 当前网页对话累计上下文，completion = 本次输出。"""
    with CTX_LOCK:
        p = int(CTX["tokens"])
    c = int(est_tokens(out_text))
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def ctx_account_out(text: str) -> None:
    ctx_add(est_tokens(text))
    tx_add("助手", text)


def _txt_file(name: str, text: str) -> dict:
    return {"name": name, "mime": "text/plain",
            "b64": base64.b64encode(text.encode("utf-8")).decode("ascii")}


class CanceledError(RuntimeError):
    """任务被取消：调用方应按「已取消」收尾，而不是当失败处理。"""


def run_internal(prompts, files, new_chat: bool = False) -> str:
    """在网页里跑一个内部任务（摘要 / 灌入摘要），返回回复文本，不下发给客户端。"""
    job = Job(list(prompts), list(files), MODELS[0])
    job.new_chat = new_chat
    with JOBS_LOCK:
        JOBS[job.id] = job
    WAITING.put(job)
    parts = []
    try:
        for kind, text in consume(job):
            if kind == "content":
                parts.append(text)
    except RuntimeError as e:
        if job.canceled:
            # 面板取消的是这个内部任务：整个压缩流程应当中止，
            # 不能静默改用本地兜底继续跑（否则用户取消了任务却照常执行）
            raise CanceledError("压缩已取消") from None
        raise
    finally:
        if not job.picked:
            job.dead = True
        with JOBS_LOCK:
            JOBS.pop(job.id, None)
    return "".join(parts).strip()


def clean_summary(text: str) -> str:
    text = (text or "").strip()
    text = re.sub(r"^```[A-Za-z0-9_-]*\s*\n", "", text)
    text = re.sub(r"\n```\s*$", "", text)
    return text.strip()


def local_summary() -> str:
    """网页写摘要失败时的兜底：最近若干轮对话的原文节选。"""
    with TRANSCRIPT_LOCK:
        items = list(TRANSCRIPT[-40:])
    body = "\n".join(f"[{who}] {t}" for who, t in items)
    text = "（自动摘要失败，以下是最近对话的原文节选，较早内容已丢失）\n" + body
    return text[-SUMMARY_MAX_CHARS:]


def save_summary(text: str) -> None:
    try:
        with open(SUMMARY_FILE, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception as e:
        log(f"保存摘要失败: {e}")


def ctx_fresh(job: Job, notify) -> None:
    """客户端自己开了新话题：不带摘要，只让网页先换一个干净的新对话。"""
    with CTX_LOCK:
        old = int(CTX["tokens"])
        job.prev_ctx = dict(CTX)
        CTX["tokens"] = 0.0
        CTX["rollovers"] += 1
        CTX["last_rollover"] = time.time()
    with TRANSCRIPT_LOCK:
        job.prev_transcript = list(TRANSCRIPT)
        del TRANSCRIPT[:]
    job.new_chat = True
    job.stage = "fresh"
    with TOOLS_LOCK:
        TOOLS["sig"] = None
        TOOLS["names"] = []
    bump("compactions")
    msg = (f"网页对话上下文已约 {old} tokens（阈值 {CTX_TRIGGER}），"
           f"本次是新话题，直接在全新对话里开始")
    notify(msg)
    log("上下文换新对话（新话题，不带摘要）", source="gateway",
        action="context.fresh", tags=["context"], old_tokens=old,
        trigger=CTX_TRIGGER, job=job.id[:8])


def rollover(sys_text: str, no_role: bool, notify, triggered_by: str = "auto") -> None:
    """压缩并换新对话。失败抛 RuntimeError。调用方必须已持有 RUN_LOCK。"""
    with CTX_LOCK:
        cur = int(CTX["tokens"])
    t0 = time.time()
    notify(f"上下文约 {cur} tokens，接近阈值 {CTX_TRIGGER}，正在压缩并开启新对话…")
    log("开始压缩上下文", source="gateway", action="context.compress",
        tags=["context"], tokens=cur, trigger=CTX_TRIGGER)

    # 1. 在旧对话里让网页写交接摘要
    summary = ""
    try:
        summary = clean_summary(run_internal(
            [SUMMARY_PROMPT.format(limit=SUMMARY_ASK_CHARS)], []))
    except CanceledError:
        raise                     # 压缩被取消：中止整个流程，不落任何状态
    except RuntimeError as e:
        log(f"网页摘要失败: {e}", level="WARN", source="gateway",
            action="context.summary_fail", tags=["context", "error"], error=str(e))
    if len(summary) < 30:
        summary = local_summary()
        notify("网页没有返回有效摘要，改用本地对话节选作为摘要")
    if len(summary) > SUMMARY_MAX_CHARS:
        summary = summary[:SUMMARY_MAX_CHARS] + "\n[摘要过长，已截断]"
        log("摘要过长，已截断", level="WARN", source="gateway",
            action="context.summary_truncate", tags=["context"],
            limit=SUMMARY_MAX_CHARS)
    save_summary(summary)
    log(f"    摘要 {len(summary)} 字，已存 {os.path.basename(SUMMARY_FILE)}",
        source="gateway", action="context.summary", tags=["context"],
        chars=len(summary), file=os.path.basename(SUMMARY_FILE))

    # 2. 新对话里灌入：设定 + 摘要附件 + 原对话开头的系统指令
    files, parts = [], []
    if ROLE_TEXT and not no_role:
        files.append(_txt_file("role.txt", ROLE_TEXT))
        parts.append(ROLE_NOTE)
    files.append(_txt_file("context_summary.txt", summary))
    parts.append(HANDOFF_NOTE)
    if sys_text:
        parts.append("[原对话开头的系统指令，继续严格遵守]\n" + sys_text[:4000])
    prompt = "\n\n".join(parts)

    try:
        reply = run_internal([prompt], files, new_chat=True)
    except CanceledError:
        raise                     # 压缩被取消：中止整个流程，不落任何状态
    except RuntimeError as e:
        raise RuntimeError(
            f"自动开启新对话失败：{e}。摘要已保存在 {os.path.basename(SUMMARY_FILE)}；"
            f"可以手动点“开启新对话”并重新点油猴“启动”。")
    log(f"    新对话已就绪，接续回复 {reply[:60]!r}")

    with CTX_LOCK:
        CTX["tokens"] = est_tokens(prompt) + est_files(files) + est_tokens(reply)
        CTX["rollovers"] += 1
        CTX["last_rollover"] = time.time()
    with TRANSCRIPT_LOCK:
        TRANSCRIPT[:] = [("摘要", summary[:2000])]
    with TURN_LOCK:
        TURN["injected"] = True
    with TOOLS_LOCK:
        TOOLS["sig"] = None             # 新对话里还没有工具定义，下一个请求会重新附上
        TOOLS["names"] = []
    bump("compactions")
    notify(f"已压缩并开启新对话（摘要 {len(summary)} 字，用时 {time.time() - t0:.0f}s）")
    log(f"上下文压缩完成（摘要 {len(summary)} 字）", source="gateway",
        action="context.rollover", tags=["context"], tokens_before=cur,
        summary_chars=len(summary), seconds=round(time.time() - t0, 1),
        triggered_by=triggered_by)


# ----------------------------------------------------------------------------
# 工具调用模拟：tools → 附件；网页回复里的 <tool_call> → 标准 tool_calls
# ----------------------------------------------------------------------------

TOOL_OPEN = "<tool_call>"
_TC_RE = re.compile(r"<tool_call>\s*(.*?)\s*(?:</tool_call>|$)", re.S)

TOOLS_NOTE = ("[附件 tools.txt 定义了可用工具和调用格式，请严格遵守；"
              "不要复述、确认或讨论这份说明。]")

TOOLS_HEAD = """你可以调用下列工具。需要调用时，整条回复只输出下面格式的块（可连续输出多个），块外不要有文字：
<tool_call>
{"name": "工具名", "arguments": {"参数名": "参数值"}}
</tool_call>

规则：
1. arguments 必须是合法 JSON；字符串里的换行写 \\n，双引号写 \\"。
2. 每个块只放一个调用；一次需要多个工具就输出多个块。
3. 收到以“【工具结果 工具名】”开头的消息后，根据结果继续调用，或直接用普通文字答复。
4. 不需要工具时不要输出 <tool_call>；只能使用下面列出的工具，不要编造。

可用工具：
"""


def get_tools(body: dict):
    """返回 (有效工具列表, tool_choice)。tool_choice == "none" 视为不启用工具。"""
    tools = body.get("tools") or []
    if not tools and body.get("functions"):         # 旧版 functions 写法
        tools = [{"type": "function", "function": f} for f in body["functions"]]
    choice = body.get("tool_choice", body.get("function_call"))
    valid = [t for t in tools if isinstance(t, dict)
             and isinstance(t.get("function"), dict) and t["function"].get("name")]
    if not valid or choice == "none":
        return [], choice
    return valid, choice


def tools_text(tools) -> str:
    out = [TOOLS_HEAD]
    for t in tools:
        fn = t["function"]
        desc = str(fn.get("description") or "").strip()[:1500]
        schema = json.dumps(fn.get("parameters") or {}, ensure_ascii=False,
                            separators=(",", ":"))[:4000]
        out.append(f"### {fn['name']}\n说明：{desc or '（无）'}\n参数（JSON Schema）：{schema}\n")
    return "\n".join(out)


def choice_note(choice) -> str:
    if choice == "required":
        return "[本轮必须调用一个工具，不要直接用文字回答。]"
    if isinstance(choice, dict):
        name = (choice.get("function") or {}).get("name") or choice.get("name")
        if name:
            return f"[本轮必须调用工具 {name}。]"
    return ""


def attach_tools(job: Job, tools, choice) -> None:
    """工具定义没交给当前网页对话（或变了）时，作为 tools.txt 附件随本次任务发出。"""
    names = [t["function"]["name"] for t in tools]
    job.tool_names = set(names)
    sig = hashlib.md5(json.dumps(tools, ensure_ascii=False, sort_keys=True,
                                 default=str).encode("utf-8")).hexdigest()
    with TOOLS_LOCK:
        need = TOOLS["sig"] != sig
        TOOLS["sig"] = sig
        TOOLS["names"] = names
    if need and job.prompts:
        job.files.append(_txt_file("tools.txt", tools_text(tools)))
        job.prompts[0] = TOOLS_NOTE + "\n" + job.prompts[0]
        log(f"    附带工具定义 {len(tools)} 个", source="gateway",
            action="tools.attach", tags=["tools", "job"], job=job.id[:8],
            count=len(tools), names=names)
    note = choice_note(choice)
    if note and job.prompts:
        job.prompts[-1] = job.prompts[-1] + "\n" + note


def _loads_lenient(raw: str):
    raw = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", raw.strip())
    raw = re.sub(r"\s*```$", "", raw).strip()
    for strict in (True, False):
        try:
            return json.loads(raw, strict=strict)
        except Exception:
            pass
    i, j = raw.find("{"), raw.rfind("}")
    if 0 <= i < j:
        try:
            return json.loads(raw[i:j + 1], strict=False)
        except Exception:
            pass
    return None


def parse_tool_calls(text: str, names=None):
    """返回 (标记之前的文字, [OpenAI 格式 tool_calls])。没有有效调用时 calls 为空。"""
    idx = text.find(TOOL_OPEN)
    if idx < 0:
        return text.strip(), []
    head = text[:idx].strip()
    calls = []
    for m in _TC_RE.finditer(text[idx:]):
        obj = _loads_lenient(m.group(1))
        if not isinstance(obj, dict):
            continue
        name = obj.get("name")
        if not name or (names and name not in names):
            continue
        args = obj.get("arguments", obj.get("parameters", {}))
        if isinstance(args, str):
            parsed = _loads_lenient(args)
            args = parsed if isinstance(parsed, dict) else {"input": args}
        if not isinstance(args, dict):
            args = {}
        calls.append({"id": "call_" + uuid.uuid4().hex[:24], "type": "function",
                      "function": {"name": name,
                                   "arguments": json.dumps(args, ensure_ascii=False)}})
    return head, calls


class ToolFilter:
    """流式时把 <tool_call> 块拦下来：标记之前的文字照常下发，标记开始后的内容留到结束再解析。"""

    def __init__(self):
        self.buf = ""
        self.hit = False

    def feed(self, text: str) -> str:
        self.buf += text
        if self.hit:
            return ""
        i = self.buf.find(TOOL_OPEN)
        if i >= 0:
            out, self.buf, self.hit = self.buf[:i], self.buf[i:], True
            return out
        keep = 0                          # 末尾可能是标记的前半截，先扣住
        for n in range(min(len(TOOL_OPEN) - 1, len(self.buf)), 0, -1):
            if TOOL_OPEN.startswith(self.buf[-n:]):
                keep = n
                break
        out = self.buf[:len(self.buf) - keep]
        self.buf = self.buf[len(self.buf) - keep:]
        return out

    def finish(self) -> str:
        out, self.buf = self.buf, ""
        return out


# ----------------------------------------------------------------------------
# HTTP 处理
# ----------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "DSWebBridge/1.0"

    def log_message(self, fmt, *args):
        pass

    # ---- 基础 -------------------------------------------------------

    def _chunked(self) -> bool:
        return "chunked" in (self.headers.get("Transfer-Encoding") or "").lower()

    def _read_body(self) -> bytes:
        if self._chunked():
            chunks = []
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                try:
                    size = int(line.split(b";")[0], 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            return b"".join(chunks)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        return self.rfile.read(length) if length > 0 else b""

    def _read_json(self) -> dict:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            log(f"请求体不是合法 JSON（{len(raw)} 字节）")
            return {}

    def _cors(self):
        """局域网直连支持：允许浏览器/WebView 跨域调用（DS 口袋等前端 App）。"""
        origin = self.headers.get("Origin")
        self.send_header("Access-Control-Allow-Origin", origin or "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Authorization, Content-Type, X-Bridge-Key")
        if origin:
            self.send_header("Vary", "Origin")

    def do_OPTIONS(self):
        """跨域预检（OPTIONS）一律放行。"""
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _json(self, status: int, payload: dict):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _auth(self) -> bool:
        key = (self.headers.get("Authorization") or "").replace("Bearer ", "").strip()
        alt = (self.headers.get("X-Bridge-Key") or "").strip()
        return key == API_KEY or alt == API_KEY

    def _sse_start(self):
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.close_connection = True

    def _sse_raw(self, text: str):
        data = text.encode("utf-8")
        self.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
        self.wfile.flush()

    def _sse(self, obj: dict):
        self._sse_raw("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n")

    def _sse_end(self):
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _sse_open(self, job: Job):
        """发出流式响应头和 role 块（压缩期间也要先开流，避免客户端干等）。"""
        self._sse_start()
        self._sse({"id": "chatcmpl-" + job.id[:20], "object": "chat.completion.chunk",
                   "created": int(job.created), "model": job.client_model,
                   "choices": [{"index": 0, "delta": {"role": "assistant"},
                                "finish_reason": None}]})

    def _sse_notice(self, job: Job, msg: str):
        """非标准字段 ds_notice：给本项目的客户端显示，其它 OpenAI 客户端会忽略。"""
        self._sse({"id": "chatcmpl-" + job.id[:20], "object": "chat.completion.chunk",
                   "created": int(job.created), "model": job.client_model,
                   "choices": [{"index": 0, "delta": {}, "finish_reason": None}],
                   "ds_notice": msg})

    def _fail(self, job: Job, msg: str, stream: bool, started: bool):
        if stream and started:
            self._sse({"error": {"message": msg, "type": "upstream_error"}})
            self._sse_raw("data: [DONE]\n\n")
            try:
                self._sse_end()
            except Exception:
                pass
            return
        return self._json(502, {"error": {"message": msg, "type": "upstream_error"}})

    # ---- GET --------------------------------------------------------

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")

        if path in ("/bridge/next",):
            return self._bridge_next()

        if path == "/bridge/cancel":
            return self._bridge_cancel()

        if path == "/ctx/status":
            if not self._auth():
                return self._json(401, {"error": {"message": "API Key 错误"}})
            return self._json(200, ctx_status())

        if path in ("/status", "/v1/status"):
            if not self._auth():
                return self._json(401, {"error": {"message": "API Key 错误"}})
            return self._json(200, status_snapshot())

        if path in ("/v1", "/v1/models", "/models"):
            if not self._auth():
                return self._json(401, {"error": {"message": "API Key 错误",
                                                  "type": "invalid_request_error"}})
            now = int(time.time())
            return self._json(200, {
                "object": "list",
                "data": [{"id": m, "object": "model", "created": now,
                          "owned_by": "deepseek-web"} for m in MODELS],
            })

        self._json(404, {"error": {"message": f"未知路径 {self.path}"}})

    # ---- POST -------------------------------------------------------

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")

        if path in ("/v1", "/v1/chat/completions", "/chat/completions"):
            return self._chat()
        if path == "/ctx/compact":
            return self._ctx_compact()
        if path == "/control":
            return self._control()
        if path.startswith("/bridge/") and not self._auth():
            log(f"    {path} 鉴权失败", level="WARN", source="bridge",
                action="bridge.auth_fail", tags=["bridge", "security"],
                path=path)
            return self._json(401, {"error": {"message": "Key 错误"}})
        if path == "/bridge/chunk":
            return self._bridge_chunk()
        if path == "/bridge/done":
            return self._bridge_done()
        if path == "/bridge/log":
            return self._bridge_log()
        if path == "/bridge/reset":
            touch_bridge()
            reset_all()
            log("已重置：清空同步状态与设定标记，下次请求重新上传设定",
                source="bridge", action="bridge.reset", tags=["bridge", "control"])
            return self._json(200, {"ok": True})

        self._json(404, {"error": {"message": f"未知路径 {self.path}"}})

    # ---- OpenAI 兼容 ------------------------------------------------

    def _chat(self):
        if not self._auth():
            return self._json(401, {"error": {"message": "API Key 错误",
                                              "type": "invalid_request_error"}})
        bump("requests")

        with STATUS_LOCK:
            last = STATUS["last_poll"]
        if time.time() - last > 35:
            bump("errors")
            log("拒绝请求：浏览器桥未连接", level="WARN", source="client",
                action="chat.reject", tags=["http", "bridge"],
                reason="bridge_offline")
            return self._json(503, {"error": {
                "message": "浏览器桥未连接。请打开 https://chat.deepseek.com，"
                           "在油猴面板点“启动”后再请求。",
                "type": "service_unavailable"}})

        body = self._read_json()
        msgs = body.get("messages") or []
        stream = bool(body.get("stream"))
        tools, tool_choice = get_tools(body)
        extra = [k for k in body if k not in ("model", "messages", "stream", "stream_options",
                                              "tools", "tool_choice", "functions",
                                              "function_call", "parallel_tool_calls")]
        if extra:
            log("    忽略参数: " + ", ".join(extra), source="client",
                action="chat.ignore_params", tags=["http"], params=extra)
        sopt = body.get("stream_options") or {}
        include_usage = isinstance(sopt, dict) and bool(sopt.get("include_usage"))
        no_role = (self.headers.get("X-No-Role") or "").strip().lower() in ("1", "true", "yes")
        # 客户端每次都会带上 system 消息；压缩换新对话时要把它重新交给新对话
        sys_text = _render_delta([m for m in msgs if m.get("role") == "system"])
        with CTX_LOCK:
            CTX["last_sys"] = sys_text
            CTX["last_no_role"] = no_role
        log("← 收到请求 model=%s messages=%d stream=%s%s%s" % (
            body.get("model"), len(msgs), body.get("stream"),
            "（agent 模式，跳过设定）" if no_role else "",
            f" tools={len(tools)}" if tools else ""),
            source="client", action="chat.request", tags=["http", "request"],
            model=body.get("model"), messages=len(msgs), stream=stream,
            tools=len(tools), no_role=no_role,
            remote=self.client_address[0] if self.client_address else "")
        log("    消息序列 " + "/".join(
            f"{str(m.get('role'))[:5]}:{len(str(m.get('content') or ''))}" for m in msgs),
            source="client", action="chat.sequence", tags=["http", "request"],
            sequence=[f"{str(m.get('role'))[:5]}:{len(str(m.get('content') or ''))}"
                      for m in msgs])

        try:
            job = build_job(body, no_role)
        except ValueError as e:
            bump("errors")
            log(f"拒绝请求：{e}", level="WARN", source="client",
                action="chat.bad_request", tags=["http", "error"], error=str(e))
            return self._json(400, {"error": {"message": str(e),
                                              "type": "invalid_request_error"}})

        if job.replay:
            bump("replays")
            return self._replay(job, stream)

        if not RUN_LOCK.acquire(timeout=120):
            bump("errors")
            log("拒绝请求：上一轮还没结束", level="WARN", source="client",
                action="chat.reject", tags=["http", "busy"], reason="busy")
            return self._json(429, {"error": {"message": "上一轮对话还没结束",
                                              "type": "rate_limit_error"}})

        started = False                 # 流式响应头是否已发出
        notices = []

        def notify(msg: str):
            log("⟳ " + msg, source="gateway", action="context.notice",
                tags=["context"], job=job.id[:8])
            notices.append(msg)
            if stream and started:
                try:
                    self._sse_notice(job, msg)
                except Exception:
                    pass

        try:
            mode = ctx_decide(job)
            if mode:
                if stream:
                    self._sse_open(job)
                    started = True
                try:
                    if mode == "fresh":
                        ctx_fresh(job, notify)
                    else:
                        rollover(sys_text, no_role, notify)
                except CanceledError as e:
                    # 压缩期间被取消：按「已取消」收尾。
                    # 此时尚未 dispatch、未 commit_sync，上下文与同步状态都没动过，无需回退。
                    job.canceled = True
                    job.error = str(e) or "已取消"
                    job.stage = "canceled"
                    log(f"压缩期间已取消: {job.error}", level="WARN", source="gateway",
                        action="chat.cancel", tags=["job", "cancel", "context"],
                        job=job.id[:8], error=job.error)
                    if stream and started:
                        self._sse({"error": {"message": job.error, "type": "canceled"}})
                        self._sse_raw("data: [DONE]\n\n")
                        try:
                            self._sse_end()
                        except Exception:
                            pass
                        return
                    return self._json(499, {"error": {"message": job.error,
                                                      "type": "canceled"}})
                except RuntimeError as e:
                    job.error = str(e)
                    job.stage = "error"
                    log(f"自动换新对话失败: {e}", level="ERROR", source="gateway",
                        action="chat.error", tags=["context", "error"],
                        job=job.id[:8], error=str(e))
                    return self._fail(job, str(e), stream, started)
            if tools:
                attach_tools(job, tools, tool_choice)
            ctx_account_in(job)
            with JOBS_LOCK:
                JOBS[job.id] = job
            job.stage = "queued"
            WAITING.put(job)
            commit_sync(job)
            bump("jobs")
            log(f"→ 下发任务 {job.id[:8]}（{len(job.prompts)} 段文本，"
                f"{len(job.files)} 个附件{'，先开新对话' if job.new_chat else ''}）",
                source="gateway", action="job.dispatch", tags=["job"],
                job=job.id[:8], prompts=len(job.prompts), files=len(job.files),
                new_chat=bool(job.new_chat), tools=len(tools), stream=stream)
            if stream:
                self._stream(job, include_usage, started)
            else:
                self._blocking(job, notices)
        finally:
            with JOBS_LOCK:
                JOBS.pop(job.id, None)
            RUN_LOCK.release()
            if job.stage not in ("done", "error", "canceled"):
                job.stage = "error" if job.error else "done"
            if job.stage == "error":
                bump("errors")
            elif job.stage == "done":
                bump("ok")
            with RUNTIME_LOCK:
                RUNTIME["last_job"] = _job_view(job)
            log(f"<<< 请求结束 {job.id[:8]} 总用时 {time.time() - job.created:.1f}s",
                level="ERROR" if job.stage == "error" else "INFO",
                source="gateway", action="chat.finish", tags=["http", "job"],
                job=job.id[:8], stage=job.stage,
                seconds=round(time.time() - job.created, 1),
                content_chars=job.content_chars, reason_chars=job.reason_chars,
                tool_calls=job.tool_calls, error=job.error)

    def _chunk(self, cid, created, model, delta, finish=None, **extra):
        obj = {"id": cid, "object": "chat.completion.chunk", "created": created,
               "model": model, "choices": [{"index": 0, "delta": delta,
                                            "finish_reason": finish}]}
        obj.update(extra)
        self._sse(obj)

    def _emit_tool_calls(self, cid, created, model, calls):
        """按 OpenAI 流式格式下发 tool_calls：先给 id/name，再给 arguments。"""
        for i, tc in enumerate(calls):
            self._chunk(cid, created, model, {"tool_calls": [{
                "index": i, "id": tc["id"], "type": "function",
                "function": {"name": tc["function"]["name"], "arguments": ""}}]})
            self._chunk(cid, created, model, {"tool_calls": [{
                "index": i, "function": {"arguments": tc["function"]["arguments"]}}]})

    def _replay(self, job: Job, stream: bool):
        msg = job.replay
        bump("ok")
        log(f"重复请求 {job.id[:8]}，直接返回上一次结果", source="gateway",
            action="chat.replay", tags=["http", "cache"], job=job.id[:8],
            tool_calls=len(msg.get("tool_calls") or []), stream=stream)
        cid = "chatcmpl-" + job.id[:20]
        created = int(time.time())
        finish = "tool_calls" if msg.get("tool_calls") else "stop"

        if not stream:
            return self._json(200, {
                "id": cid, "object": "chat.completion", "created": created,
                "model": job.client_model,
                "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            })

        content = msg.get("content") or ""
        self._sse_start()
        self._chunk(cid, created, job.client_model, {"role": "assistant"})
        for i in range(0, len(content), 200):
            self._chunk(cid, created, job.client_model, {"content": content[i:i + 200]})
        if msg.get("tool_calls"):
            self._emit_tool_calls(cid, created, job.client_model, msg["tool_calls"])
        self._chunk(cid, created, job.client_model, {}, finish)
        self._sse_raw("data: [DONE]\n\n")
        try:
            self._sse_end()
        except Exception:
            pass

    def _ctx_compact(self):
        """POST /ctx/compact：立即压缩当前网页对话并换新对话（不需要客户端先发消息）。"""
        if not self._auth():
            return self._json(401, {"error": {"message": "API Key 错误"}})
        bump("controls")
        log("收到手动压缩请求", source="panel", action="control.compact",
            tags=["control", "context"])
        code, payload = self._compact_now("manual", wait=5)
        return self._json(code, payload)

    def _compact_now(self, triggered_by: str = "manual", wait: float = 5):
        with STATUS_LOCK:
            last = STATUS["last_poll"]
        if time.time() - last > 35:
            log("手动压缩失败：浏览器桥未连接", level="WARN", source="panel",
                action="control.compact", tags=["control", "bridge"],
                error="bridge_offline")
            return 503, {"error": {"message": "浏览器桥未连接"}}
        if not RUN_LOCK.acquire(timeout=wait):
            log("手动压缩失败：上一轮还没结束", level="WARN", source="panel",
                action="control.compact", tags=["control", "busy"],
                error="busy")
            return 429, {"error": {"message": "上一轮对话还没结束"}}
        try:
            with CTX_LOCK:
                sys_text, no_role = CTX["last_sys"], CTX["last_no_role"]
            msgs = []
            rollover(sys_text, no_role, lambda m: msgs.append(m) or None,
                     triggered_by=triggered_by)
            return 200, {"ok": True, "notices": msgs, **ctx_status()}
        except CanceledError:
            log("手动压缩已取消", level="WARN", source="panel",
                action="control.compact", tags=["control", "cancel"])
            return 200, {"ok": False, "canceled": True, "message": "已取消",
                         "notices": msgs}
        except RuntimeError as e:
            log(f"手动压缩失败: {e}", level="ERROR", source="panel",
                action="control.compact", tags=["control", "error"], error=str(e))
            return 502, {"error": {"message": str(e), "type": "upstream_error"}}
        finally:
            RUN_LOCK.release()

    def _control(self):
        """POST /control：状态面板的控制入口。"""
        if not self._auth():
            return self._json(401, {"error": {"message": "API Key 错误"}})
        body = self._read_json()
        action = str(body.get("action") or "").strip().lower()
        bump("controls")
        log(f"控制台操作: {action or '(空)'}", source="panel",
            action="control." + (action or "unknown"), tags=["control", "panel"],
            **{k: v for k, v in body.items()
               if k not in ("action", "level", "source", "tags", "message")})

        if action in ("reset", "reset_context", "reset_bridge"):
            reset_all()
            return self._json(200, {"ok": True, "status": status_snapshot()})

        if action == "reload_role":
            global ROLE_TEXT, ROLE_NAME
            ROLE_TEXT, ROLE_NAME = load_role()
            with TURN_LOCK:
                TURN["injected"] = False
            log(f"已重载设定 {ROLE_NAME}（{len(ROLE_TEXT)} 字）",
                source="panel", action="control.reload_role", tags=["control", "role"],
                file=ROLE_NAME, chars=len(ROLE_TEXT))
            return self._json(200, {"ok": True, "role": {
                "name": ROLE_NAME, "chars": len(ROLE_TEXT)}})

        if action == "compact":
            code, payload = self._compact_now("manual", wait=5)
            return self._json(code, payload)

        if action == "cancel":
            target = _pick_cancel_target()
            if target is None:
                return self._json(200, {"ok": False,
                                        "message": "没有正在执行的任务",
                                        "status": status_snapshot()})
            if not cancel_job(target, reason="面板取消", by="panel"):
                return self._json(200, {"ok": False,
                                        "message": "任务刚好已结束，未再取消",
                                        "status": status_snapshot()})
            return self._json(200, {"ok": True, "canceled": target.id[:8],
                                    "status": status_snapshot()})

        if action == "config":
            global CTX_AUTO, CTX_TRIGGER
            if "ctx_auto" in body:
                CTX_AUTO = bool(body.get("ctx_auto"))
            if "ctx_trigger" in body:
                try:
                    CTX_TRIGGER = max(1000, min(1000000, int(body.get("ctx_trigger"))))
                except (TypeError, ValueError):
                    return self._json(400, {"error": {"message": "ctx_trigger 必须是数字"}})
            log(f"配置更新：自动压缩={CTX_AUTO} 阈值={CTX_TRIGGER}",
                source="panel", action="control.config", tags=["control", "context"],
                ctx_auto=CTX_AUTO, ctx_trigger=CTX_TRIGGER)
            return self._json(200, {"ok": True, "config": {
                "ctx_auto": CTX_AUTO, "ctx_trigger": CTX_TRIGGER}})

        if action == "clear_logs":
            dslog.clear()
            log("日志已清空", source="panel", action="control.clear_logs",
                tags=["control", "log"])
            return self._json(200, {"ok": True})

        if action == "status":
            return self._json(200, {"ok": True, "status": status_snapshot()})

        return self._json(400, {"error": {"message": f"未知控制动作 {action}"}})

    def _collect(self, job: Job):
        parts, reason, turn0 = [], [], []
        for kind, text in consume(job):
            if kind == "content":
                parts.append(text)
            elif kind == "reasoning":
                reason.append(text)
            else:                       # turn0：首轮上传设定那一次的对话
                turn0.append(text)
        content = "".join(parts).strip() or "".join(reason).strip()
        return content, "".join(parts), "".join(reason), "".join(turn0).strip()

    def _blocking(self, job: Job, notices=None):
        try:
            content, raw, reason, turn0 = self._collect(job)
        except RuntimeError as e:
            job.error = str(e)
            if job.canceled:
                job.stage = "canceled"
                log(f"已取消: {e}", level="WARN", source="gateway",
                    action="chat.cancel", tags=["job", "cancel"],
                    job=job.id[:8], error=str(e))
                return self._json(499, {"error": {"message": str(e),
                                                  "type": "canceled"}})
            job.stage = "error"
            log(f"本轮失败: {e}", level="ERROR", source="gateway",
                action="chat.error", tags=["job", "error"], job=job.id[:8],
                error=str(e))
            rollback_unpicked(job)
            return self._json(502, {"error": {"message": str(e), "type": "upstream_error"}})

        job.content_chars = len(raw)
        job.reason_chars = len(reason)
        job.turn0_chars = len(turn0)
        job.stage = "done"
        log(f"网页回复 {job.id[:8]} content={len(raw)}字 思考={len(reason)}字 "
            f"第0轮={len(turn0)}字 预览={content[:80]!r}",
            source="bridge", action="chat.reply", tags=["job", "reply"],
            job=job.id[:8], content_chars=len(raw), reason_chars=len(reason),
            turn0_chars=len(turn0), preview=content[:80])

        message = {"role": "assistant", "content": content}
        finish = "stop"
        if job.tool_names:
            head, calls = parse_tool_calls(raw, job.tool_names)
            if calls:
                message = {"role": "assistant", "content": head or None, "tool_calls": calls}
                finish = "tool_calls"
                job.tool_calls = len(calls)
                log(f"    解析到 {len(calls)} 个工具调用: "
                    + ", ".join(c["function"]["name"] for c in calls),
                    source="gateway", action="tool.parse", tags=["tools", "job"],
                    job=job.id[:8], count=len(calls),
                    names=[c["function"]["name"] for c in calls])
            elif TOOL_OPEN in raw:
                log("    回复里有 <tool_call> 但解析不出有效调用，按普通文字返回",
                    level="WARN", source="gateway", action="tool.parse_fail",
                    tags=["tools", "error"], job=job.id[:8])
        if reason.strip():
            message["reasoning_content"] = reason.strip()
        usage = ctx_usage(raw + reason)
        ctx_account_out(raw + turn0)
        with LAST_LOCK:
            LAST["message"] = dict(message)

        payload = {
            "id": "chatcmpl-" + job.id[:20],
            "object": "chat.completion",
            "created": int(time.time()),
            "model": job.client_model,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": usage,
        }
        if turn0:
            payload["ds_turn0"] = turn0
        if notices:
            payload["ds_notice"] = "；".join(notices)
        self._json(200, payload)

    def _stream(self, job: Job, include_usage: bool = False, started: bool = False):
        cid = "chatcmpl-" + job.id[:20]
        created = int(job.created)
        model = job.client_model
        if not started:
            self._sse_open(job)

        tf = ToolFilter() if job.tool_names else None
        parts, reason, turn0 = [], [], []
        try:
            for kind, text in consume(job):
                if kind == "content":
                    parts.append(text)
                    out = tf.feed(text) if tf else text
                    if out:
                        self._chunk(cid, created, model, {"content": out})
                elif kind == "reasoning":
                    reason.append(text)
                    self._chunk(cid, created, model, {"reasoning_content": text})
                else:
                    # 第0轮（上传设定）的对话，用非标准字段单独下发，不影响正文
                    turn0.append(text)
                    self._chunk(cid, created, model, {}, None, ds_turn0=text)
        except RuntimeError as e:
            job.error = str(e)
            if job.canceled:
                job.stage = "canceled"
                log(f"流式已取消: {e}", level="WARN", source="gateway",
                    action="chat.cancel", tags=["job", "stream", "cancel"],
                    job=job.id[:8], error=str(e))
                self._sse({"error": {"message": str(e), "type": "canceled"}})
            else:
                job.stage = "error"
                log(f"流式中断: {e}", level="ERROR", source="gateway",
                    action="chat.error", tags=["job", "stream", "error"],
                    job=job.id[:8], error=str(e))
                rollback_unpicked(job)
                self._sse({"error": {"message": str(e), "type": "upstream_error"}})

        full = "".join(parts)
        calls, head = [], ""
        if tf:
            if tf.hit:
                head, calls = parse_tool_calls(tf.buf, job.tool_names)
                if calls:
                    self._emit_tool_calls(cid, created, model, calls)
                    log(f"    解析到 {len(calls)} 个工具调用: "
                        + ", ".join(c["function"]["name"] for c in calls),
                        source="gateway", action="tool.parse",
                        tags=["tools", "job"], job=job.id[:8], count=len(calls),
                        names=[c["function"]["name"] for c in calls])
                else:
                    log("    回复里有 <tool_call> 但解析不出有效调用，按普通文字返回",
                        level="WARN", source="gateway", action="tool.parse_fail",
                        tags=["tools", "error"], job=job.id[:8])
                    self._chunk(cid, created, model, {"content": tf.buf})
            else:
                rest = tf.finish()
                if rest:
                    self._chunk(cid, created, model, {"content": rest})
            if calls:
                head = full[:full.find(TOOL_OPEN)].strip()

        content = full.strip()
        if not content and reason:
            content = "".join(reason).strip()
            log(f"    content 为空，改用思考文本（{len(content)}字）",
                level="WARN", source="gateway", action="chat.fallback",
                tags=["job", "stream"], job=job.id[:8], chars=len(content))
            self._chunk(cid, created, model, {"content": content})

        job.content_chars = len(full)
        job.reason_chars = len("".join(reason))
        job.turn0_chars = len("".join(turn0))
        job.tool_calls = len(calls)
        if not job.error:
            job.stage = "done"
        log(f"网页回复 {job.id[:8]} content={len(full)}字 "
            f"思考={len(''.join(reason))}字 第0轮={len(''.join(turn0))}字 "
            f"预览={content[:80]!r}",
            level="ERROR" if job.error else "INFO", source="bridge",
            action="chat.reply", tags=["job", "reply"], job=job.id[:8],
            content_chars=len(full), reason_chars=len("".join(reason)),
            turn0_chars=len("".join(turn0)), tool_calls=len(calls),
            preview=content[:80], stream=True)

        usage = ctx_usage(full + "".join(reason))
        ctx_account_out(full + "".join(turn0))
        if not job.canceled:          # 取消的回复只发出去，不缓存，重试不会命中半截内容
            with LAST_LOCK:
                if calls:
                    LAST["message"] = {"role": "assistant", "content": head or None,
                                       "tool_calls": calls}
                else:
                    LAST["message"] = {"role": "assistant", "content": content}

        self._chunk(cid, created, model, {}, "tool_calls" if calls else "stop")
        if include_usage:
            self._sse({"id": cid, "object": "chat.completion.chunk", "created": created,
                       "model": model, "choices": [], "usage": usage})
        self._sse_raw("data: [DONE]\n\n")
        try:
            self._sse_end()
        except Exception:
            pass

    # ---- 浏览器桥 ----------------------------------------------------

    def _bridge_next(self):
        if not self._auth():
            log("    /bridge/next 鉴权失败：面板里填的 Key 和服务端不一致",
                level="WARN", source="bridge", action="bridge.auth_fail",
                tags=["bridge", "security"])
            return self._json(401, {"error": {"message": "Key 错误"}})
        touch_bridge()
        while True:
            try:
                job = WAITING.get(timeout=PICK_TIMEOUT)
            except queue.Empty:
                log("    /bridge/next 空转：队列里没有任务", level="DEBUG",
                    source="bridge", action="bridge.poll", tags=["bridge"],
                    queue=0)
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if job.dead:
                log(f"    丢弃已作废任务 {job.id[:8]}", level="WARN",
                    source="gateway", action="job.discard", tags=["job", "bridge"],
                    job=job.id[:8])
                continue
            if job.canceled:
                log(f"    丢弃已取消任务 {job.id[:8]}", level="WARN",
                    source="gateway", action="job.cancel_discard",
                    tags=["job", "cancel", "bridge"], job=job.id[:8])
                continue
            break
        job.picked = True
        job.picked_at = time.time()
        job.stage = "picked"
        bump("picked")
        log(f"    脚本已领取任务 {job.id[:8]}", source="bridge",
            action="bridge.pick", tags=["bridge", "job"], job=job.id[:8],
            prompts=len(job.prompts), files=len(job.files),
            new_chat=bool(job.new_chat))
        self._json(200, {"id": job.id, "prompts": job.prompts,
                         "files": job.files, "thinking": False,
                         "new_chat": bool(job.new_chat)})

    def _bridge_cancel(self):
        """GET /bridge/cancel?job=<id>：长轮询等待取消信号。

        油猴脚本在任务执行期间一直挂着这个请求，面板一取消就毫秒级返回，
        脚本据此点击网页“停止生成”。等待 8 秒没有取消就返回 204，脚本再续。
        """
        if not self._auth():
            log("    /bridge/cancel 鉴权失败", level="WARN", source="bridge",
                action="bridge.auth_fail", tags=["bridge", "security"])
            return self._json(401, {"error": {"message": "Key 错误"}})
        touch_bridge()
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        job_id = (qs.get("job") or [""])[0]
        job = _find_job(job_id)
        if not job:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if job.cancel.wait(8):
            return self._json(200, {"cancel": True, "id": job.id})
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _bridge_chunk(self):
        touch_bridge()
        body = self._read_json()
        job_id = body.get("id")
        job = _find_job(job_id)
        last_round = len(job.prompts) - 1 if job else 0
        for ev in body.get("events") or []:
            kind = ev.get("kind")
            if kind not in ("content", "reasoning", "turn0"):
                continue
            text = ev.get("text") or ""
            r = ev.get("round")
            if (kind in ("content", "reasoning") and isinstance(r, int)
                    and r < last_round):
                # 中间轮（上传设定那一次）的内容属于第0轮，单独回传
                kind = "turn0"
            bump("chunks")
            if job:
                now = time.time()
                job.last_event = now
                job.stage = "streaming"
                if kind == "content":
                    job.content_chars += len(text)
                elif kind == "reasoning":
                    job.reason_chars += len(text)
                else:
                    job.turn0_chars += len(text)
            dslog.emit("DEBUG", "bridge", "bridge.chunk",
                       f"{kind} +{len(text)}字",
                       tags=["bridge", "stream"],
                       job=(job.id[:8] if job else str(job_id)[:8]),
                       kind=kind, round=r, chars=len(text),
                       text=text[:200], unknown=not bool(job))
            if job:
                job.events.put((kind, text))
        self._json(200, {"ok": True})

    def _bridge_done(self):
        touch_bridge()
        body = self._read_json()
        job = _find_job(body.get("id"))
        ok = bool(body.get("ok")) and not body.get("error")
        usage = body.get("usage")
        if usage is not None:
            with CTX_LOCK:
                CTX["real_usage"] = usage     # 仅记录，不参与触发判断
        canceled = bool(body.get("canceled"))
        if job and not canceled:       # 已取消的任务不再唤醒，避免覆盖取消状态
            if ok:
                job.events.put(("done", ""))
            else:
                job.error = str(body.get("error") or "网页生成失败")
                job.events.put(("error", job.error))
        log(f"网页回传结束 {str(body.get('id'))[:8]} ok={ok}"
            + ("（已取消）" if canceled else ""),
            level="INFO" if ok else ("WARN" if canceled else "ERROR"), source="bridge",
            action="bridge.done", tags=["bridge", "job"],
            job=str(body.get("id"))[:8], ok=ok, usage=usage,
            error=body.get("error"), unknown=not bool(job))
        self._json(200, {"ok": True})

    def _bridge_log(self):
        body = self._read_json()
        msg = str(body.get("msg") or "")[:500]
        action = str(body.get("action") or "bridge.log")
        tags = body.get("tags") or ["bridge"]
        if not isinstance(tags, list):
            tags = [str(tags)]
        attrs = body.get("attrs") if isinstance(body.get("attrs"), dict) else {}
        attrs = {k: v for k, v in attrs.items()
                 if k not in ("level", "source", "action", "tags")}
        level = body.get("level") or ("ERROR" if "失败" in msg or "异常" in msg else "INFO")
        log("[桥] " + msg[:300], level=level, source="bridge", action=action,
            tags=tags, **attrs)
        self._json(200, {"ok": True})


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()


def _find_job(job_id) -> Job:
    with JOBS_LOCK:
        return JOBS.get(job_id or "")


def _job_view(job: Job) -> dict:
    now = time.time()
    return {
        "id": job.id[:8],
        "stage": job.stage,
        "picked": bool(job.picked),
        "dead": bool(job.dead),
        "canceled": bool(job.canceled),
        "new_chat": bool(job.new_chat),
        "prompts": len(job.prompts),
        "files": len(job.files),
        "age": round(now - job.created, 1),
        "picked_age": round(now - job.picked_at, 1) if job.picked_at else 0,
        "last_event_age": round(now - job.last_event, 1) if job.last_event else None,
        "content_chars": job.content_chars,
        "reason_chars": job.reason_chars,
        "turn0_chars": job.turn0_chars,
        "tool_calls": job.tool_calls,
        "error": job.error,
        "model": job.client_model,
    }


def status_snapshot() -> dict:
    """给 Tk 控制台和 /status 用的状态快照（不包含提示词正文）。"""
    now = time.time()
    with STATUS_LOCK:
        last_poll = STATUS["last_poll"]
    with SYNC_LOCK:
        sync_count = len(SYNC["fps"])
    with TOOLS_LOCK:
        tool_names = list(TOOLS.get("names") or [])
        tool_sig = TOOLS.get("sig")
    with JOBS_LOCK:
        jobs = sorted(JOBS.values(), key=lambda j: j.created,
                      reverse=True)
    with RUNTIME_LOCK:
        last_job = dict(RUNTIME["last_job"]) if RUNTIME["last_job"] else None
    with STATS_LOCK:
        stats = dict(STATS)
    age = round(now - last_poll, 1) if last_poll else None
    return {
        "version": VERSION,
        "host": HOST,
        "port": PORT,
        "now": round(now, 3),
        "uptime": round(now - STARTED, 1),
        "bridge": {
            "online": bool(last_poll) and (now - last_poll) <= 35,
            "last_poll": round(last_poll, 3) if last_poll else 0,
            "age": age,
        },
        "busy": RUN_LOCK.locked(),
        "queue": WAITING.qsize(),
        "jobs": [_job_view(j) for j in jobs],
        "last_job": last_job,
        "ctx": ctx_status(),
        "role": {"name": ROLE_NAME, "chars": len(ROLE_TEXT)},
        "tools": {"attached": bool(tool_sig), "names": tool_names},
        "sync": {"messages": sync_count},
        "stats": stats,
    }


class QuietServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[0]
        if exc in (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            return
        log(f"服务异常: {exc}")


def make_server(host: str | None = None, port: int | None = None) -> QuietServer:
    global STARTED
    STARTED = time.time()
    return QuietServer((host or HOST, port or PORT), Handler)


def main():
    global ROLE_TEXT, ROLE_NAME
    ROLE_TEXT, ROLE_NAME = load_role()

    log("=" * 62, action="server.banner", tags=["server"])
    log(f"  DeepSeek Web -> OpenAI 网关 v{VERSION}")
    log(f"  接口地址 : http://{HOST}:{PORT}/v1")
    log(f"  API Key  : {API_KEY}")
    log(f"  模型     : {', '.join(MODELS)}")
    if ROLE_TEXT:
        log(f"  角色设定 : {ROLE_NAME}（{len(ROLE_TEXT)} 字，首次请求作为附件上传）")
        dslog.emit("INFO", "server", "role.load", "载入角色设定",
                   tags=["role", "startup"], file=ROLE_NAME,
                   chars=len(ROLE_TEXT))
    else:
        log("  角色设定 : 未找到 txt（纯转发模式）")
        dslog.emit("WARN", "server", "role.load", "未找到角色设定",
                   tags=["role", "startup"])
    log(f"  上下文   : {'自动压缩开' if CTX_AUTO else '自动压缩关'}，"
        f"估算达到 {CTX_TRIGGER} tokens 时压缩并开新对话")
    log(f"  日志文件 : {LOG_FILE}（结构化日志 {dslog.event_path()}）")
    log("")
    log("  使用步骤：")
    log("    1. 浏览器打开 https://chat.deepseek.com 并登录")
    log("    2. 手动点“开启新对话”，停在那个对话里")
    log("    3. 油猴面板点“启动”")
    log("    4. 客户端填 http://127.0.0.1:%d/v1，Key 填 %s" % (PORT, API_KEY))
    log("    5. 双击 panel.bat 可打开 Tk 状态台/日志台")
    log("=" * 62)

    try:
        server = make_server()
    except OSError as e:
        log(f"启动失败：端口 {PORT} 已被占用或不可用（{e}）",
            level="ERROR", source="server", action="server.start_fail",
            tags=["server", "error"], host=HOST, port=PORT, error=str(e))
        log("请先关闭旧的 server.py 实例，再重新启动。")
        return

    dslog.emit("INFO", "server", "server.start", f"服务已启动 {HOST}:{PORT}",
               tags=["server", "startup"], host=HOST, port=PORT,
               version=VERSION, ctx_auto=CTX_AUTO, ctx_trigger=CTX_TRIGGER,
               role=ROLE_NAME, role_chars=len(ROLE_TEXT))

    stop_reason = {"why": ""}

    def _on_stop(signum, _frame):
        # 面板停止 / Ctrl+C 都走这里，让 finally 有机会写收尾日志
        stop_reason["why"] = "SIGTERM" if signum == getattr(signal, "SIGTERM", None) else "SIGINT"
        raise KeyboardInterrupt

    for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None)):
        if sig is not None:
            try:
                signal.signal(sig, _on_stop)
            except Exception:
                pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        why = stop_reason["why"]
        log("已停止" + (f"（收到 {why}）" if why else ""),
            action="server.stop", tags=["server"], reason=why or "manual")
    finally:
        server.server_close()
        dslog.emit("INFO", "server", "server.stop", "服务已停止",
                   tags=["server"], host=HOST, port=PORT,
                   reason=stop_reason["why"] or "manual",
                   uptime=round(time.time() - STARTED, 1))


if __name__ == "__main__":
    main()
