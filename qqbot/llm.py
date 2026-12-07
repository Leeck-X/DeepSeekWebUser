#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""官方 DeepSeek API 客户端（非本地代理）。

- 端点默认 https://api.deepseek.com（OpenAI 兼容路径 /chat/completions）
- 原生 function calling：run_agent() 负责多轮工具循环
- 零第三方依赖，urllib 实现；429/5xx 退避重试
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

DEFAULT_BASE = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-chat"


class LLMError(RuntimeError):
    pass


def _post(base, key, payload, timeout=120.0):
    url = base.rstrip("/") + "/chat/completions"
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + key},
        method="POST")
    last = None
    for i in range(3):                     # 429/5xx 退避
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            last = LLMError(f"HTTP {e.code}: {body}")
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(2 * (i + 1))
                continue
            raise last
        except Exception as e:
            raise LLMError(f"网络错误: {e}")
    raise last or LLMError("重试耗尽")


def run_agent(base, key, model, messages, tools, tool_runner,
              max_rounds: int = 6, timeout=120.0):
    """标准工具循环：

    调 API → 有 tool_calls 就执行 tool_runner(name, args_dict) 并回灌结果，
    直到模型给出纯文本（或轮数耗尽）。返回最终文本。
    """
    msgs = list(messages)
    for _ in range(max_rounds):
        data = _post(base, key, {"model": model, "messages": msgs,
                                 "tools": tools, "temperature": 0.8},
                     timeout)
        try:
            choice = data["choices"][0]["message"]
        except Exception:
            raise LLMError("响应缺少 choices: " + json.dumps(data)[:300])
        calls = choice.get("tool_calls") or []
        if not calls:
            return choice.get("content") or ""
        msgs.append({"role": "assistant", "content": choice.get("content") or "",
                     "tool_calls": calls})
        for c in calls:
            fn = c.get("function", {})
            name = fn.get("name", "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            try:
                result = tool_runner(name, args)
                out = json.dumps(result, ensure_ascii=False)
            except Exception as e:
                out = json.dumps({"error": str(e)}, ensure_ascii=False)
            msgs.append({"role": "tool", "tool_call_id": c.get("id", ""),
                         "name": name, "content": out})
    raise LLMError("工具轮数耗尽，模型没有给出最终答复")


def est_tokens(text: str) -> float:
    """粗略 token 估算（DeepSeek 中文占比高）：CJK 0.7/字，其余 3.5 字符/token。
    只用于窗口预算，不精确计费。"""
    t = text or ""
    cjk = sum(1 for c in t if ord(c) > 0x2E7F)
    return cjk * 0.7 + max(0, len(t) - cjk) / 3.5


def chat_once(base, key, model, system, user, temperature=0.3, timeout=60.0):
    """一次性调用（无工具），内部任务用（如历史摘要压缩）。"""
    data = _post(base, key, {
        "model": model, "temperature": temperature,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}]}, timeout)
    return data["choices"][0]["message"].get("content") or ""


def load_llm(config) -> tuple:
    """从配置/环境取 (base, key, model)。"""
    base = os.environ.get("DS_API_BASE") or config.get("api_base", DEFAULT_BASE)
    key = os.environ.get("DEEPSEEK_API_KEY") or config.get("api_key", "")
    model = os.environ.get("DS_MODEL") or config.get("model", DEFAULT_MODEL)
    if not key:
        raise LLMError("未配置 API Key（config.json 的 api_key 或环境变量 "
                       "DEEPSEEK_API_KEY）")
    return base, key, model
