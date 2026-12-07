# QQ 角色状态笔记本（OneBot v11 + 官方 DeepSeek API）

把 QQ 变成一个带**持久状态**的角色机器人。数据库只是一本**笔记本**：
代码不预设任何状态，AI 自己发明键名、自己读写删（function calling），
好感度 / 理智度 / 肢体状态 / 药效……想记什么记什么。

LLM 走**官方 API**（`https://api.deepseek.com`），不是网页代理方案。

## 架构

```
NapCat / LLOneBot（QQ 协议端）
   │ 反向 WebSocket（ws://127.0.0.1:8080/）
   ▼
onebot.py ── 事件解析（@机器人/管理员/群名片） ──► bot.py
                                                  │
statedb.py ◄── set/adjust/get/clear_state ────── llm.py ──► api.deepseek.com
（states.db，一切读时现算）        （工具循环）
```

## 状态模型（核心）

| 范围 | 含义 | 典型 |
|---|---|---|
| `global` | 所有对话长期生效 | 药物效果（带每小时衰减）、理智度 |
| `user:<qq>` | 只对某个人，跨群/私聊同一份 | 对某人的态度（好感度） |
| `scene:g:<群>` / `scene:u:<qq>` | 仅当前这场对话 | 姿势、接触状态（可带闲置重置） |

特性（全部**读时现算**，断电重启后按上次更新时间自动推断，无需补偿）：

- **动态键**：AI 任意发明，不需要预先定义；
- 数值可带 `min/max` 边界、`decay_per_hour`（衰减速率）；
- 任意键可带 `expire_hours`（到期自动失效）；
- 可带 `idle_reset_hours`（所在对话闲置超时自动清除）。

⚠️ 以上时间参数**全部可选、不设任何默认值**——某条状态要不要衰减/失效/闲置
清除、时长设多少，全部由 AI 按剧情现场判断；不设就永久保留。
数值增减用 `adjust_state`。

AI 每轮都会在 system 提示里收到三份快照（global + 当前说话人 + 当前场景），
上下文里带说话人昵称/群号/是否管理员/是否@。

## 使用

1. `config.json` 填 `api_key`（或环境变量 `DEEPSEEK_API_KEY`）与 `admins`（QQ 号列表，群主/群管理员自动识别）。
2. （可选）把角色设定写成同目录 `prompt.txt`。
3. NapCat/LLOneBot 网络配置里加**反向 WebSocket** 地址 `ws://127.0.0.1:8080/`。
4. 双击 `run.bat`（或 `python bot.py`）。

群里默认只有被 @ 才回复（`group_at_only: false` 可改为全回）。

## 记忆管理（上下文超限 / 历史保留）

每场对话（scene）一份记忆，采用通行做法"**滑动窗口 + 情节摘要**"：

- 历史超过 `history_tokens` 的八成时，把最老的一半交给官方 API 压成
  "情节摘要"落盘（摘要只管剧情；数值在笔记本里另算，互不重复），
  窗口只保留最近轮次（token 预算 + `history_rounds` 轮上限，成对保留）；
- 单次请求有 `max_context_tokens` 硬护栏（system + 摘要 + 窗口 + 预留），
  绝不会把上下文发超限；
- 摘要与折叠位置持久化，**断电重启不丢**；压缩器失败自动降级硬裁保命；
- 每轮 system 注入的都是**现算快照**，AI 不依赖对话记忆数值。

## 测试（零依赖，不需要真实 QQ / API Key）

```bash
python test_statedb.py   # 31 条：衰减/失效/闲置重置/断电推断/动态键/快照
python test_history.py   # 18 条：滑动窗口+摘要压缩+护栏+断电
python test_bot.py       # 22 条：假 OneBot 客户端 + 假 LLM 端到端
```

## 文件

| 文件 | 职责 |
|---|---|
| `statedb.py` | 状态笔记本引擎（SQLite、读时现算） |
| `onebot.py` | OneBot v11 适配（反向 WS、事件折叠、回复动作） |
| `llm.py` | 官方 API 客户端 + 工具循环 |
| `bot.py` | 主线：消息 → 快照/历史 → LLM → 落库 → 回复 |
| `ws.py` | 零依赖 WebSocket（RFC6455 子集，服务端+客户端） |
| `config.json` | 配置（API Key、管理员、端口等） |

运行产物：`states.db`、`history.db`（删除即重置记忆）。
