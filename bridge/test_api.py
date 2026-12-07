#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OpenAI 接口模拟的自测（零依赖，不需要浏览器）：tools / tool_calls、usage、失败回退。

和 test_rollover.py 一样：临时目录拉起 server.py + 假油猴桥。
用法：python test_api.py
"""

import importlib.util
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

import test_rollover as tr

HERE = os.path.dirname(os.path.abspath(__file__))
check = tr.check

WEATHER = {"type": "function", "function": {
    "name": "get_weather", "description": "查询城市天气",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                   "required": ["city"]}}}
CALC = {"type": "function", "function": {
    "name": "calc", "description": "计算表达式",
    "parameters": {"type": "object", "properties": {"expr": {"type": "string"}}}}}


def call_block(name, args):
    return "<tool_call>\n" + json.dumps({"name": name, "arguments": args}, ensure_ascii=False) \
        + "\n</tool_call>"


def post(body, headers=None):
    return tr.http("POST", "/v1/chat/completions", body, headers=headers, timeout=60)[1]


def stream(body):
    """返回 (所有 chunk 的列表, 是否收到 [DONE])。"""
    body = dict(body, stream=True)
    req = urllib.request.Request(
        tr.BASE + "/v1/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + tr.KEY, "Content-Type": "application/json"})
    chunks, done = [], False
    with urllib.request.urlopen(req, timeout=60) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            piece = line[5:].strip()
            if piece == "[DONE]":
                done = True
                break
            chunks.append(json.loads(piece))
    return chunks, done


def collect(chunks):
    """把流式 chunk 还原成 (正文, tool_calls{index: {name, arguments}}, finish_reason)。"""
    text, calls, finish = "", {}, None
    for c in chunks:
        for ch in c.get("choices") or []:
            d = ch.get("delta") or {}
            text += d.get("content") or ""
            for tc in d.get("tool_calls") or []:
                slot = calls.setdefault(tc["index"], {"name": "", "arguments": "", "id": None})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                slot["name"] += fn.get("name") or ""
                slot["arguments"] += fn.get("arguments") or ""
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
    return text, calls, finish


def post_status(path, key=None):
    """发一个不带 Authorization 的裸 POST，返回状态码（不发异常）。"""
    headers = {"Content-Type": "application/json"}
    if key is not None:
        headers["X-Bridge-Key"] = key
    req = urllib.request.Request(tr.BASE + path, data=b"{}", method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def check_role_pick():
    """场景 0：load_role 不能把压缩时写出的 last_summary.txt 当成角色设定。"""
    tmp = tempfile.mkdtemp(prefix="role_test_")
    try:
        for name in ("server.py", "dslog.py"):
            shutil.copy(os.path.join(HERE, name), tmp)
        with open(os.path.join(tmp, "a.txt"), "w", encoding="utf-8") as f:
            f.write("你是 A 测试角色。")
        time.sleep(1.1)                      # 让后写的摘要 mtime 明确更新
        with open(os.path.join(tmp, "last_summary.txt"), "w", encoding="utf-8") as f:
            f.write("上一段对话的交接摘要，不应被当成角色设定。")
        spec = importlib.util.spec_from_file_location(
            "server_role_test", os.path.join(tmp, "server.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.path.insert(0, tmp)              # server.py 现在依赖同目录 dslog.py
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.path.remove(tmp)
        check(mod.ROLE_NAME == "a.txt",
              f"角色设定选 a.txt，跳过 last_summary.txt（选中 {mod.ROLE_NAME}）")
        check(mod.ROLE_TEXT == "你是 A 测试角色。", "角色设定内容是 a.txt 的正文")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    print("0. 角色设定文件：不会误选 last_summary.txt")
    check_role_pick()

    tmp = tempfile.mkdtemp(prefix="api_test_")
    for name in ("server.py", "dslog.py"):
        shutil.copy(os.path.join(HERE, name), tmp)
    with open(os.path.join(tmp, "roleplay_prompt.txt"), "w", encoding="utf-8") as f:
        f.write("你是测试角色。")
    env = dict(os.environ, DS_WEB_PORT=str(tr.PORT), DS_WEB_KEY=tr.KEY, DS_CTX_AUTO="0",
               DS_PICK_TIMEOUT="2", PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen([sys.executable, "server.py"], cwd=tmp, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    bridge = tr.FakeBridge()
    try:
        tr.wait_port()
        tr.http("POST", "/bridge/reset", {})
        bridge.start()
        time.sleep(0.5)

        # ---------- 1. tools：非流式 ----------
        print("1. 请求带 tools，网页回复 <tool_call> → 标准 tool_calls")
        def r1(i, p, rec):
            if i < len(rec["prompts"]) - 1:
                return "好"                      # 第0轮（上传设定）
            return "我先查一下。\n" + call_block("get_weather", {"city": "北京"})
        bridge.responder = r1
        hist = [{"role": "user", "content": "北京天气怎么样"}]
        data = post({"model": "deepseek-web", "messages": hist, "tools": [WEATHER]})
        job = bridge.jobs[-1]
        check("tools.txt" in job["files"] and "get_weather" in job["files"]["tools.txt"],
              "工具定义作为 tools.txt 附件交给网页")
        check("tools.txt" in job["prompts"][0], "首条提示里有 tools.txt 的说明")
        ch = data["choices"][0]
        check(ch["finish_reason"] == "tool_calls", "finish_reason = tool_calls")
        msg = ch["message"]
        check(msg["content"] == "我先查一下。", "标记前的文字保留在 content")
        tc = msg["tool_calls"][0]
        check(tc["id"].startswith("call_") and tc["type"] == "function"
              and tc["function"]["name"] == "get_weather", "tool_calls 结构正确")
        check(json.loads(tc["function"]["arguments"]) == {"city": "北京"},
              "arguments 是合法 JSON 字符串")
        u = data["usage"]
        check(u["prompt_tokens"] > 0 and u["completion_tokens"] > 0
              and u["total_tokens"] == u["prompt_tokens"] + u["completion_tokens"],
              f"usage 是估算值而不是 0（{u}）")

        # ---------- 2. 工具结果回灌 ----------
        print("2. 回灌工具结果 → 带上工具名，不重复上传工具定义")
        bridge.responder = lambda i, p, rec: "北京今天晴，20 度。"
        hist2 = hist + [msg, {"role": "tool", "tool_call_id": tc["id"], "content": "晴 20度"}]
        n0 = len(bridge.jobs)
        data = post({"model": "deepseek-web", "messages": hist2, "tools": [WEATHER]})
        job = bridge.jobs[n0]
        check(job["prompts"][-1].startswith("【工具结果 get_weather】\n晴 20度"),
              "工具结果带上了工具名")
        check("tools.txt" not in job["files"], "工具定义没变，不重复上传")
        check(data["choices"][0]["finish_reason"] == "stop"
              and data["choices"][0]["message"]["content"] == "北京今天晴，20 度。",
              "最终答复按普通文字返回")

        # ---------- 3. 工具变了 ----------
        print("3. 工具列表变化 → 重新上传")
        n0 = len(bridge.jobs)
        hist3 = hist2 + [data["choices"][0]["message"], {"role": "user", "content": "再算个数"}]
        post({"model": "deepseek-web", "messages": hist3, "tools": [WEATHER, CALC]})
        job = bridge.jobs[n0]
        check("tools.txt" in job["files"] and "calc" in job["files"]["tools.txt"],
              "新的工具定义已重新附上")

        # ---------- 4. 流式 tool_call，标记被拆开 ----------
        print("4. 流式：<tool_call> 被拆成多段也不会漏进正文")
        pieces = ["好的<tool", "_call>{\"name\":\"get_wea",
                  "ther\",\"arguments\":{\"city\":\"上海\"}}</tool", "_call>"]
        bridge.responder = lambda i, p, rec: pieces if i == len(rec["prompts"]) - 1 else "好"
        chunks, done = stream({"model": "deepseek-web", "tools": [WEATHER],
                               "stream_options": {"include_usage": True},
                               "messages": [{"role": "user", "content": "上海天气"}]})
        text, calls, finish = collect(chunks)
        check(done and finish == "tool_calls", "以 tool_calls 结束并收到 [DONE]")
        check(text == "好的" and "<tool" not in text, f"正文只有标记前的文字（{text!r}）")
        check(len(calls) == 1 and calls[0]["name"] == "get_weather"
              and json.loads(calls[0]["arguments"]) == {"city": "上海"}
              and calls[0]["id"], "流式 tool_calls：id/name 与 arguments 正确拼出")
        usage_chunks = [c for c in chunks if c.get("usage")]
        check(usage_chunks and usage_chunks[-1]["usage"]["prompt_tokens"] > 0,
              "include_usage 时最后带有估算 usage")

        # ---------- 5. 流式普通文字里含 '<' ----------
        print("5. 流式：普通文字里的 '<' 不被误扣")
        bridge.responder = lambda i, p, rec: ["你好<", "b>世界<", "tool"] \
            if i == len(rec["prompts"]) - 1 else "好"
        chunks, done = stream({"model": "deepseek-web", "tools": [WEATHER],
                               "messages": [{"role": "user", "content": "随便聊"}]})
        text, calls, finish = collect(chunks)
        check(text == "你好<b>世界<tool" and not calls and finish == "stop",
              f"文字完整送达，按 stop 结束（{text!r}）")

        # ---------- 6. 解析失败 / 乱编工具名 ----------
        print("6. 坏 JSON、未知工具名 → 当普通文字返回")
        for bad in ["<tool_call>{oops}</tool_call>",
                    call_block("no_such_tool", {"a": 1})]:
            bridge.responder = lambda i, p, rec, b=bad: b if i == len(rec["prompts"]) - 1 else "好"
            data = post({"model": "deepseek-web", "tools": [WEATHER],
                         "messages": [{"role": "user", "content": "x"}]})
            ch = data["choices"][0]
            check(ch["finish_reason"] == "stop" and "tool_calls" not in ch["message"]
                  and "<tool_call>" in ch["message"]["content"], f"回退为文字：{bad[:30]}…")

        # ---------- 7. tool_choice=none ----------
        print("7. tool_choice=none → 不附工具、不解析")
        n0 = len(bridge.jobs)
        bridge.responder = lambda i, p, rec: call_block("get_weather", {"city": "x"}) \
            if i == len(rec["prompts"]) - 1 else "好"
        data = post({"model": "deepseek-web", "tools": [WEATHER], "tool_choice": "none",
                     "messages": [{"role": "user", "content": "y"}]})
        check("tools.txt" not in bridge.jobs[n0]["files"], "没有附工具定义")
        check(data["choices"][0]["finish_reason"] == "stop", "回复按普通文字返回")

        # ---------- 8. tool_choice=required ----------
        print("8. tool_choice=required → 提示里要求必须调用")
        n0 = len(bridge.jobs)
        bridge.responder = lambda i, p, rec: "ok"
        post({"model": "deepseek-web", "tools": [WEATHER], "tool_choice": "required",
              "messages": [{"role": "user", "content": "z"}]})
        check("必须调用" in bridge.jobs[n0]["prompts"][-1], "末尾追加了“必须调用工具”的要求")

        # ---------- 9. 任务没被领走 → 回退，重试原样重发 ----------
        print("9. 桥掉线导致任务没被领走 → 重试能原样重发（不命中旧缓存）")
        bridge.responder = None
        bridge.stop = True
        bridge.join(timeout=10)
        msgs = [{"role": "user", "content": "重试测试-唯一内容"}]
        err = None
        try:
            post({"model": "deepseek-web", "messages": msgs})
        except urllib.error.HTTPError as e:
            err = json.loads(e.read().decode("utf-8"))["error"]["message"]
        check(err is not None and "没有领取" in err, "第一次失败：桥没有领取任务")

        bridge2 = tr.FakeBridge()
        bridge2.jobs = bridge.jobs
        bridge2.start()
        time.sleep(0.5)
        n0 = len(bridge2.jobs)
        data = post({"model": "deepseek-web", "messages": msgs})
        sent = [j for j in bridge2.jobs[n0:] if any("重试测试-唯一内容" in p for p in j["prompts"])]
        check(len(sent) == 1, f"网页只收到 1 次这条消息（实际 {len(sent)}），没有重复也没有漏发")
        check(data["choices"][0]["message"]["content"].startswith("回复#"),
              "拿到的是这次新任务的回复，不是上一轮缓存")
        bridge2.stop = True
        bridge2.join(timeout=10)

        # ---------- 10. 桥回传接口鉴权 ----------
        print("10. 桥回传接口：不带 Key / 错误 Key → 401")
        for path in ("/bridge/reset", "/bridge/chunk", "/bridge/done", "/bridge/log"):
            no_key, wrong = post_status(path), post_status(path, "wrong-key")
            check(no_key == 401 and wrong == 401,
                  f"{path} 无 Key={no_key} / 错误 Key={wrong}，均为 401")

        # ---------- 11. 状态快照与控制接口 ----------
        print("11. /status 与 /control：鉴权、字段、配置与未知动作")

        def raw_call(method, path, body=None, key=None):
            headers = {"Content-Type": "application/json"}
            if key is not None:
                headers["Authorization"] = "Bearer " + key
            data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
            req = urllib.request.Request(tr.BASE + path, data=data,
                                         method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    raw = r.read()
                    return r.status, (json.loads(raw.decode("utf-8")) if raw else None)
            except urllib.error.HTTPError as e:
                return e.code, None

        no_key, _ = raw_call("GET", "/status")
        wrong_key, _ = raw_call("GET", "/v1/status", key="wrong")
        code, st = raw_call("GET", "/status", key=tr.KEY)
        check(no_key == 401 and wrong_key == 401 and code == 200,
              f"/status 鉴权：无 Key={no_key} / 错 Key={wrong_key} / 正确={code}")
        need = {"version", "uptime", "bridge", "busy", "queue", "jobs", "ctx",
                "role", "tools", "sync", "stats"}
        check(need.issubset(st or {}), f"状态快照字段齐全（{sorted(need)}）")
        check(st["ctx"].get("auto") is not None and st["ctx"].get("trigger"),
              "上下文状态带 auto / trigger，面板开关能回填")

        code, data = raw_call("POST", "/control", {"action": "config",
                                                    "ctx_auto": True, "ctx_trigger": 1234},
                              key=tr.KEY)
        check(code == 200 and data["config"] == {"ctx_auto": True, "ctx_trigger": 1234},
              "control config：返回生效后的配置")
        check(raw_call("GET", "/status", key=tr.KEY)[1]["ctx"]["trigger"] == 1234,
              "config 之后 /status 里的阈值同步更新")
        bad_code, _ = raw_call("POST", "/control", {"action": "config",
                                                     "ctx_trigger": "abc"}, key=tr.KEY)
        check(bad_code == 400, "非法阈值返回 400")

        code, data = raw_call("POST", "/control", {"action": "reload_role"}, key=tr.KEY)
        check(code == 200 and data["role"]["name"] == "roleplay_prompt.txt"
              and data["role"]["chars"] == len("你是测试角色。"),
              "reload_role：重新读取设定文件")
        code, data = raw_call("POST", "/control", {"action": "reset"}, key=tr.KEY)
        check(code == 200 and data.get("ok") and data.get("status", {}).get("queue") == 0,
              "reset：返回重置后的状态快照")
        code, _ = raw_call("POST", "/control", {"action": "no_such_action"}, key=tr.KEY)
        check(code == 400, "未知动作返回 400")
        code, _ = raw_call("POST", "/control", {"action": "status"}, key="wrong")
        check(code == 401, "control 接口同样校验 Key")

        # ---------- 12. 取消任务 ----------
        print("12. 取消任务：/control cancel → /bridge/cancel 立即返回 → 流式以 canceled 结束")
        code, data = raw_call("POST", "/control", {"action": "cancel"}, key=tr.KEY)
        check(code == 200 and data.get("ok") is False, "没有任务时 cancel 返回 ok=false")

        code, _ = raw_call("GET", "/bridge/cancel?job=not-exist")
        check(code == 401, "/bridge/cancel 校验 Key")

        tr.http("POST", "/bridge/log", {"msg": "cancel test online"})   # 让服务端认为桥在线
        result = {}

        def do_stream():
            body = json.dumps({"model": "deepseek-web", "stream": True,
                               "messages": [{"role": "user",
                                             "content": "取消测试-唯一内容"}]},
                              ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                tr.BASE + "/v1/chat/completions", data=body,
                headers={"Authorization": "Bearer " + tr.KEY,
                         "Content-Type": "application/json"})
            errs = []
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    for raw in r:
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        piece = line[5:].strip()
                        if piece == "[DONE]":
                            result["done"] = True
                            break
                        obj = json.loads(piece)
                        if obj.get("error"):
                            errs.append(obj["error"])
            except Exception as e:
                result["exc"] = str(e)
            result["errors"] = errs

        th = threading.Thread(target=do_stream, daemon=True)
        th.start()

        job = None
        for _ in range(5):
            _, job = tr.http("GET", "/bridge/next", timeout=10)
            if job:
                break
        check(bool(job and job.get("id")), "假桥领取到任务")
        jid = job["id"]

        # 和真实脚本一样：取消前先挂上长轮询，取消后它应当立即返回
        cres = {}

        def wait_cancel():
            t0 = time.time()
            cst, cdata = raw_call("GET", "/bridge/cancel?job=" + jid, key=tr.KEY)
            cres["code"], cres["data"] = cst, cdata
            cres["cost"] = time.time() - t0

        thc = threading.Thread(target=wait_cancel, daemon=True)
        thc.start()
        time.sleep(0.3)                # 让长轮询先挂上
        code, data = raw_call("POST", "/control", {"action": "cancel"}, key=tr.KEY)
        check(code == 200 and data.get("canceled") == jid[:8],
              "/control cancel 返回被取消的任务 id")

        thc.join(timeout=10)
        check(cres.get("code") == 200 and (cres.get("data") or {}).get("cancel") is True
              and cres.get("cost", 99) < 3,
              f"/bridge/cancel 立即返回取消（{cres.get('cost', 99):.2f}s）")

        th.join(timeout=10)
        check(result.get("done") is True, "流式请求以 [DONE] 结束")
        check(any(e.get("type") == "canceled" for e in result.get("errors") or []),
              "流式错误类型为 canceled")

        cst2 = 200
        for _ in range(20):            # 等请求线程从 JOBS 里移除任务
            cst2, _ = raw_call("GET", "/bridge/cancel?job=" + jid, key=tr.KEY)
            if cst2 == 204:
                break
            time.sleep(0.1)
        check(cst2 == 204, "任务结束后 /bridge/cancel 返回 204")

        # ---------- 13. canceled 的 done 不唤醒客户端 ----------
        print("13. /bridge/done 带 canceled=true → 不唤醒客户端")
        tr.http("POST", "/bridge/log", {"msg": "cancel done test online"})
        res13 = {}

        def do_stream13():
            body = json.dumps({"model": "deepseek-web", "stream": True,
                               "messages": [{"role": "user",
                                             "content": "取消回传-唯一内容"}]},
                              ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                tr.BASE + "/v1/chat/completions", data=body,
                headers={"Authorization": "Bearer " + tr.KEY,
                         "Content-Type": "application/json"})
            errs = []
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    for raw in r:
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        piece = line[5:].strip()
                        if piece == "[DONE]":
                            res13["done"] = True
                            break
                        obj = json.loads(piece)
                        if obj.get("error"):
                            errs.append(obj["error"])
            except Exception as e:
                res13["exc"] = str(e)
            res13["errors"] = errs

        th13 = threading.Thread(target=do_stream13, daemon=True)
        th13.start()
        job = None
        for _ in range(5):
            _, job = tr.http("GET", "/bridge/next", timeout=10)
            if job:
                break
        check(bool(job and job.get("id")), "假桥领取到任务")
        jid = job["id"]

        tr.http("POST", "/bridge/done", {"id": jid, "ok": True, "canceled": True})
        time.sleep(0.6)
        check(th13.is_alive() and not res13.get("done"),
              "canceled 的 done 不会让请求提前结束")
        code, data = raw_call("POST", "/control", {"action": "cancel"}, key=tr.KEY)
        check(code == 200 and data.get("canceled") == jid[:8], "随后取消成功")
        th13.join(timeout=10)
        check(res13.get("done") is True
              and any(e.get("type") == "canceled" for e in res13.get("errors") or []),
              "最终仍以 canceled + [DONE] 结束")

        # ---------- 14. 取消排队未领取的任务 ----------
        print("14. 取消排队未领取的任务 → 回退同步，重试原样重发")
        tr.http("POST", "/bridge/log", {"msg": "queued cancel test online"})
        msgs14 = [{"role": "user", "content": "排队取消-唯一内容"}]
        res14 = {}

        def do_post14():
            try:
                res14["data"] = post({"model": "deepseek-web", "messages": msgs14})
            except urllib.error.HTTPError as e:
                res14["code"] = e.code
                try:
                    res14["body"] = json.loads(e.read().decode("utf-8"))
                except Exception:
                    res14["body"] = {}
            except Exception as e:
                res14["exc"] = str(e)

        th14 = threading.Thread(target=do_post14, daemon=True)
        th14.start()
        jid8 = None
        for _ in range(80):
            st14 = raw_call("GET", "/status", key=tr.KEY)[1]
            jobs14 = st14.get("jobs") or []
            if jobs14 and jobs14[0].get("stage") == "queued":
                jid8 = jobs14[0]["id"]
                break
            time.sleep(0.05)
        check(bool(jid8), "请求已排队等待网页领取")
        code, data = raw_call("POST", "/control", {"action": "cancel"}, key=tr.KEY)
        check(code == 200 and data.get("canceled") == jid8, "取消的是排队中的任务")
        th14.join(timeout=10)
        check(res14.get("code") == 499
              and ((res14.get("body") or {}).get("error") or {}).get("type") == "canceled",
              "客户端收到 499 + type=canceled")

        bridge3 = tr.FakeBridge()
        bridge3.start()
        try:
            n0 = len(bridge3.jobs)
            data = post({"model": "deepseek-web", "messages": msgs14})
            sent = [j for j in bridge3.jobs[n0:]
                    if any("排队取消-唯一内容" in p for p in j["prompts"])]
            check(len(sent) == 1, "重试时消息被原样重发一次")
            check(data["choices"][0]["message"]["content"].startswith("回复#"),
                  "拿到的是新任务的回复")
        finally:
            bridge3.stop = True
            bridge3.join(timeout=10)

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
