#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
上下文压缩功能的自测（零依赖，不需要浏览器）。

它会在临时目录里拉起一个 server.py（阈值调得很小），再用一个“假油猴桥”
线程扮演网页，验证三个场景：
  1. 上下文超阈值 → 先在旧对话写摘要 → 开新对话灌入 role.txt + 摘要 → 再处理原消息
  2. 网页摘要失败（返回空）→ 用本地对话节选兜底，同样能换新对话
  3. 客户端从头开始（新话题）且上下文已超 → 只开新对话，不写摘要

用法：python test_rollover.py
"""

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
KEY = "sk-test"


def _free_port():
    import socket
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        return sk.getsockname()[1]


PORT = _free_port()          # server.py 关了端口复用，固定端口连跑两次会撞 TIME_WAIT
BASE = f"http://127.0.0.1:{PORT}"
TRIGGER = 1000

SUMMARY_MARK = "[系统指令·上下文压缩]"


def http(method, path, body=None, headers=None, timeout=60):
    h = {"Authorization": "Bearer " + KEY, "X-Bridge-Key": KEY,
         "Content-Type": "application/json"}
    h.update(headers or {})
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return r.status, (json.loads(raw.decode("utf-8")) if raw else None)


class FakeBridge(threading.Thread):
    """扮演油猴脚本：领任务、记录、按规则回复。"""

    def __init__(self):
        super().__init__(daemon=True)
        self.jobs = []                 # 收到的任务记录
        self.stop = False
        self.summary_mode = "ok"       # ok / empty
        self.fail_new_chat = False     # True 时，要求开新对话的任务一律失败
        self.responder = None          # 自定义回复：f(轮次, 提示文本, 任务记录) -> str | [str] | None
        self.stall_summary = False     # True 时，摘要任务领取后不回传（测压缩中取消）
        self.pad = "好" * 300          # 每次回复附带的填充，让上下文涨得快

    def run(self):
        while not self.stop:
            try:
                st, job = http("GET", "/bridge/next", timeout=30)
            except Exception:
                time.sleep(0.2)
                continue
            if not job:
                continue
            try:
                self.handle(job)
            except Exception:
                if not self.stop:        # 收尾时服务器已关，连接错误是正常的
                    raise

    def handle(self, job):
        prompts = job["prompts"]
        rec = {"prompts": prompts, "new_chat": job.get("new_chat", False),
               "files": {f["name"]: base64.b64decode(f["b64"]).decode("utf-8")
                         for f in job.get("files", [])}}
        self.jobs.append(rec)
        if self.stall_summary and any(p.startswith(SUMMARY_MARK) for p in prompts):
            return                      # 领取但一直不回传：模拟摘要长时间生成中
        if self.fail_new_chat and rec["new_chat"]:
            http("POST", "/bridge/done",
                 {"id": job["id"], "ok": False, "error": "找不到“开启新对话”按钮"})
            return
        events = []
        for i, p in enumerate(prompts):
            if self.responder:
                out = self.responder(i, p, rec)
                pieces = [out] if isinstance(out, str) else list(out or [])
                for t in pieces:
                    if t:
                        events.append({"kind": "content", "text": t, "round": i})
                continue
            if p.startswith(SUMMARY_MARK):
                text = "" if self.summary_mode == "empty" else \
                    "用户在测试上下文压缩，已确认三个场景，下一步等待结果。" * 3
            else:
                text = f"回复#{len(self.jobs)}第{i}轮 " + self.pad
            if text:
                events.append({"kind": "content", "text": text, "round": i})
        http("POST", "/bridge/chunk", {"id": job["id"], "events": events})
        http("POST", "/bridge/done", {"id": job["id"], "ok": True})


def chat(history, extra_headers=None):
    st, data = http("POST", "/v1/chat/completions",
                    {"model": "deepseek-web", "messages": history, "stream": False},
                    headers=extra_headers, timeout=120)
    return data


def chat_stream(history, extra_headers=None):
    """返回 (按顺序的事件列表, 是否收到 [DONE])。事件: ("notice"|"content"|"error", 文本)。"""
    h = {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"}
    h.update(extra_headers or {})
    body = json.dumps({"model": "deepseek-web", "messages": history, "stream": True},
                      ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + "/v1/chat/completions", data=body, headers=h)
    events, done = [], False
    with urllib.request.urlopen(req, timeout=120) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            piece = line[5:].strip()
            if piece == "[DONE]":
                done = True
                break
            obj = json.loads(piece)
            if obj.get("error"):
                events.append(("error", obj["error"]["message"]))
            if obj.get("ds_notice"):
                events.append(("notice", obj["ds_notice"]))
            delta = (obj.get("choices") or [{}])[0].get("delta") or {}
            if delta.get("content"):
                events.append(("content", delta["content"]))
    return events, done


def push_context(history, big, ratio=0.9):
    """把上下文推到阈值的 ratio 附近（不触发压缩）。"""
    for _ in range(30):
        if http("GET", "/ctx/status")[1]["tokens"] > TRIGGER * ratio * 0.8:
            break
        history.append({"role": "user", "content": "填充 " + big})
        chat(history)


def wait_port():
    for _ in range(50):
        try:
            http("GET", "/v1/models", timeout=2)
            return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("server 没起来")


def check(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg)
    if not cond:
        raise SystemExit(1)


def main():
    tmp = tempfile.mkdtemp(prefix="rollover_test_")
    for name in ("server.py", "dslog.py"):
        shutil.copy(os.path.join(HERE, name), tmp)
    with open(os.path.join(tmp, "roleplay_prompt.txt"), "w", encoding="utf-8") as f:
        f.write("你是测试角色。")
    env = dict(os.environ, DS_WEB_PORT=str(PORT), DS_WEB_KEY=KEY,
               DS_CTX_TRIGGER=str(TRIGGER), PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen([sys.executable, "server.py"], cwd=tmp, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    bridge = FakeBridge()
    try:
        wait_port()
        http("POST", "/bridge/reset", {})
        bridge.start()
        time.sleep(0.5)

        # ---------- 场景 1：正常压缩 ----------
        print("场景 1：超阈值 → 摘要 → 新对话 → 原消息")
        big = "测" * 400
        history, notice, n0 = [], None, 0
        for i in range(12):
            history.append({"role": "user", "content": f"第{i}条 " + big})
            n0 = len(bridge.jobs)
            data = chat(history)
            if data.get("ds_notice"):
                notice = data["ds_notice"]
                break
        check(notice is not None, "响应里带有 ds_notice 提示")
        new = bridge.jobs[n0:]
        check(len(new) == 3, f"这一次请求共 3 个网页任务（摘要 / 新对话 / 原消息），实际 {len(new)}")
        s_job, h_job, u_job = new
        check(s_job["prompts"][0].startswith(SUMMARY_MARK) and not s_job["new_chat"],
              "第 1 个任务：在旧对话里写摘要（不开新对话）")
        check(h_job["new_chat"], "第 2 个任务：要求先开新对话")
        check("role.txt" in h_job["files"] and "context_summary.txt" in h_job["files"],
              "新对话附带 role.txt 和 context_summary.txt")
        check("已确认三个场景" in h_job["files"]["context_summary.txt"],
              "摘要附件内容来自网页写的摘要")
        check(not u_job["new_chat"] and u_job["prompts"][-1].startswith(f"第{i}条"),
              "第 3 个任务：原消息在新对话里正常发送")
        check(data["choices"][0]["message"]["content"].startswith("回复#"),
              "客户端拿到的是原消息的回复，不是摘要/接续的回复")
        st, info = http("GET", "/ctx/status")
        check(info["rollovers"] == 1 and info["tokens"] < TRIGGER,
              f"状态：rollovers=1，tokens 已回落到 {info['tokens']}")

        # ---------- 场景 2：网页摘要失败 → 本地兜底 ----------
        print("场景 2：网页摘要为空 → 本地节选兜底")
        bridge.summary_mode = "empty"
        notice, n0 = None, 0
        for i in range(12, 30):
            history.append({"role": "user", "content": f"第{i}条 " + big})
            n0 = len(bridge.jobs)
            data = chat(history)
            if data.get("ds_notice"):
                notice = data["ds_notice"]
                break
        check(notice is not None and "本地" in notice, "提示里说明改用本地节选")
        h_job = bridge.jobs[n0 + 1]
        check(h_job["new_chat"] and "自动摘要失败" in h_job["files"]["context_summary.txt"],
              "兜底摘要已作为附件灌进新对话")
        prev = history[-2]["content"].split(" ")[0]      # 触发压缩的那条之前的最后一条用户消息
        check(prev in h_job["files"]["context_summary.txt"],
              f"兜底节选里包含最近的用户消息（{prev}）")
        bridge.summary_mode = "ok"

        # ---------- 场景 3：客户端新话题（agent 风格，带 system） ----------
        print("场景 3：客户端从头开始且上下文已超 → 只开新对话")
        sysmsg = {"role": "system", "content": "SYSTEM-PROTOCOL: 只输出一行 >> 命令"}
        for i in range(30):                     # 先把上下文推到超阈值附近
            if http("GET", "/ctx/status")[1]["tokens"] > TRIGGER * 0.8:
                break
            history.append({"role": "user", "content": "填充 " + big})
            chat(history)
        n0 = len(bridge.jobs)
        headers = {"X-No-Role": "1"}
        data = chat([sysmsg, {"role": "user", "content": "新任务：列出目录"}], headers)
        new = bridge.jobs[n0:]
        check(len(new) == 1 and new[0]["new_chat"],
              "只有 1 个任务，并且要求先开新对话（没有摘要任务）")
        check(not any(p.startswith(SUMMARY_MARK) for j in new for p in j["prompts"]),
              "没有写摘要")

        # ---------- 场景 4：agent 压缩时系统指令被带到新对话 ----------
        print("场景 4：agent 风格对话压缩时，系统指令随摘要带进新对话")
        ag = [sysmsg, {"role": "user", "content": "任务A"}]
        chat(ag, headers)
        notice, n0 = None, 0
        for i in range(30):
            ag.append({"role": "user", "content": f"【工具输出】{i} " + big})
            n0 = len(bridge.jobs)
            data = chat(ag, headers)
            if data.get("ds_notice"):
                notice = data["ds_notice"]
                break
        check(notice is not None, "agent 对话也触发了压缩")
        h_job = bridge.jobs[n0 + 1]
        check("SYSTEM-PROTOCOL" in h_job["prompts"][0], "新对话的首条消息里带有原系统指令")
        check("role.txt" not in h_job["files"], "X-No-Role 时不附带角色设定")

        # ---------- 手动压缩接口 ----------
        print("手动：POST /ctx/compact")
        n0 = len(bridge.jobs)
        st, data = http("POST", "/ctx/compact", {})
        check(st == 200 and data["ok"] and len(bridge.jobs) - n0 == 2,
              "手动压缩成功：摘要 + 新对话共 2 个任务")

        # ---------- 场景 5：流式 ----------
        print("场景 5：流式请求触发压缩，提示先于正文到达")
        sh = [{"role": "user", "content": "流式开始 " + big}]
        chat(sh)
        events, done, n0 = [], False, 0
        for i in range(12):
            sh.append({"role": "user", "content": f"流式第{i}条 " + big})
            n0 = len(bridge.jobs)
            events, done = chat_stream(sh)
            if any(k == "notice" for k, _ in events):
                break
        kinds = [k for k, _ in events]
        check("notice" in kinds and "content" in kinds, "流里既有 ds_notice 也有正文")
        check(kinds.index("notice") < kinds.index("content"), "ds_notice 先于正文")
        check(done and "error" not in kinds, "正常以 [DONE] 结束且没有错误")
        check(len(bridge.jobs) - n0 == 3, "流式下同样是 摘要 / 新对话 / 原消息 三个任务")

        # ---------- 场景 6：新对话失败 ----------
        print("场景 6：开新对话失败 → 客户端收到明确错误")
        fh = [{"role": "user", "content": "失败测试开始 " + big}]
        chat(fh)
        push_context(fh, big)
        bridge.fail_new_chat = True
        err_non_stream, err_stream = None, None
        try:
            for i in range(12):
                fh.append({"role": "user", "content": f"失败第{i}条 " + big})
                chat(fh)
        except urllib.error.HTTPError as e:
            err_non_stream = json.loads(e.read().decode("utf-8"))["error"]["message"]
        check(err_non_stream is not None and "自动开启新对话失败" in err_non_stream
              and "last_summary.txt" in err_non_stream,
              "非流式：502 + 提示手动处理并说明摘要存放位置")
        st, info = http("GET", "/ctx/status")
        check(info["tokens"] >= TRIGGER * 0.25, "失败后上下文计数没有被错误清零")
        bridge.fail_new_chat = False

        # ---------- 场景 7：压缩写摘要期间取消 ----------
        print("场景 7：压缩（写摘要）期间点取消 → 请求以 canceled 结束，不再继续")
        bridge.stall_summary = True
        res7, n7 = {}, len(bridge.jobs)

        def do_chat7():
            try:
                res7["data"] = chat(fh)
            except urllib.error.HTTPError as e:
                res7["code"] = e.code
                try:
                    res7["body"] = json.loads(e.read().decode("utf-8"))
                except Exception:
                    res7["body"] = {}

        th7 = threading.Thread(target=do_chat7, daemon=True)
        th7.start()
        jid7 = None
        for _ in range(100):
            jobs7 = http("GET", "/status")[1].get("jobs") or []
            if jobs7 and jobs7[0].get("stage") in ("picked", "streaming"):
                jid7 = jobs7[0]["id"]
                break
            time.sleep(0.05)
        check(bool(jid7), "摘要任务已被领取、正在生成")
        st7, data7 = http("POST", "/control", {"action": "cancel"})
        check(st7 == 200 and data7.get("ok") is True and data7.get("canceled") == jid7,
              "/control cancel 取消的是正在生成的摘要任务")
        th7.join(timeout=10)
        check(res7.get("code") == 499
              and res7["body"]["error"]["type"] == "canceled",
              "客户端收到 499 + type=canceled（本地节选兜底没有继续跑）")
        st7, info7 = http("GET", "/ctx/status")
        check(info7["tokens"] >= TRIGGER * 0.25, "取消后上下文计数没有被错误清零")
        check(len(bridge.jobs) - n7 == 1, "取消后没有再派发“新对话”任务")
        jobs7 = http("GET", "/status")[1].get("jobs") or []
        check(not jobs7, "没有残留排队/执行中的任务")
        bridge.stall_summary = False

        # ---------- 场景 8：手动压缩期间取消 ----------
        print("场景 8：手动压缩期间取消 → ok=false + canceled=true")
        bridge.stall_summary = True
        res8 = {}

        def do_compact8():
            res8["st"], res8["data"] = http("POST", "/ctx/compact", {})

        th8 = threading.Thread(target=do_compact8, daemon=True)
        th8.start()
        jid8 = None
        for _ in range(100):
            jobs8 = http("GET", "/status")[1].get("jobs") or []
            if jobs8 and jobs8[0].get("stage") in ("picked", "streaming"):
                jid8 = jobs8[0]["id"]
                break
            time.sleep(0.05)
        check(bool(jid8), "手动压缩的摘要任务已被领取")
        st8, d8 = http("POST", "/control", {"action": "cancel"})
        check(st8 == 200 and d8.get("ok") is True and d8.get("canceled") == jid8,
              "取消的是手动压缩正在生成的摘要任务")
        th8.join(timeout=10)
        check(res8.get("st") == 200 and res8["data"].get("ok") is False
              and res8["data"].get("canceled") is True,
              "手动压缩返回 ok=false + canceled=true")
        bridge.stall_summary = False

        # ---------- 场景 9：流式请求在压缩中取消 ----------
        print("场景 9：流式请求压缩期间取消 → SSE 收到 canceled 错误帧 + [DONE]")
        bridge.stall_summary = True
        res9 = {}

        def do_chat9():
            try:
                res9["out"] = chat_stream(fh)
            except Exception as e:
                res9["exc"] = str(e)

        th9 = threading.Thread(target=do_chat9, daemon=True)
        th9.start()
        jid9 = None
        for _ in range(100):
            jobs9 = http("GET", "/status")[1].get("jobs") or []
            if jobs9 and jobs9[0].get("stage") in ("picked", "streaming"):
                jid9 = jobs9[0]["id"]
                break
            time.sleep(0.05)
        check(bool(jid9), "流式请求的摘要任务已被领取")
        st9, d9 = http("POST", "/control", {"action": "cancel"})
        check(st9 == 200 and d9.get("ok") is True and d9.get("canceled") == jid9,
              "取消的是流式请求正在生成的摘要任务")
        th9.join(timeout=10)
        out9 = res9.get("out") or ([], False)
        events9, done9 = out9
        errs9 = [t for k, t in events9 if k == "error"]
        check("exc" not in res9, "流式连接没有异常中断")
        check(done9, "SSE 以 [DONE] 正常收尾")
        check(any("取消" in t or "压缩" in t for t in errs9),
              f"SSE 收到 canceled 错误帧（实际错误帧: {errs9[:1]}）")
        jobs9 = http("GET", "/status")[1].get("jobs") or []
        check(not jobs9, "流式取消后没有残留任务")
        bridge.stall_summary = False

        print("\n全部通过")
    finally:
        bridge.stop = True
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
