# DeepSeek WebAgent（v0.9.1）

把**网页版 DeepSeek** 变成一个本地可调用的模型接口，并在上面跑一个自定义协议的命令行 Agent。

整条链路：`客户端 / agent.py` → `server.py（OpenAI 兼容网关）` → `油猴桥` → `网页版 DeepSeek 对话`

v0.9.1 补齐「取消」的最后一个死角：压缩进行中取消立刻生效（不再静默继续），并修复油猴双流收尾竞态；网页改版拿不到流正文时自动改读页面文本兜底。

---

## 文件说明

| 文件 | 作用 |
| --- | --- |
| `server.py` | 本地网关，监听 `127.0.0.1:8788`，提供 `/v1` OpenAI 兼容接口，把请求桥接到网页对话 |
| `dslog.py` | 结构化日志模块：`events.jsonl` 落盘 + 内存环形缓冲 + 过滤/Tailer |
| `panel.py` | Tk 状态控制台 + 日志台：连接/启动网关、重载设定、重置同步、压缩上下文、取消当前任务、筛选日志 |
| `doctor.py` | 环境自检：Python/Tk、文件、角色设定、日志、设置、油猴版本、端口与网关状态 |
| `deepseek_bridge.user.js` | 油猴脚本，注入网页版 DeepSeek，负责搬运消息（拦截 fetch、解析 `p/o/v` 补丁流） |
| `agent.py` | 手搓 Agent CLI，用 `>>` 单行命令协议驱动本地读写文件、执行命令 |
| `test_chat.py` | 命令行测试客户端，用于验证网关是否正常 |
| `test_rollover.py` | 上下文压缩功能的自测（假油猴桥，不需要浏览器） |
| `test_api.py` | OpenAI 接口模拟的自测：tools/tool_calls、usage、失败回退、`/status`、`/control`（假油猴桥） |
| `test_agent.py` | `agent.py` 的离线自测：命令解析、多行 write、edit、重试 |
| `test_panel.py` | `dslog` 字段/过滤/Tailer/清空 + `status_snapshot()` 的自测 |
| `start.bat` | 直接启动网关 |
| `panel.bat` | 双击打开 Tk 状态与日志台 |
| `launcher.bat` | 菜单式启动器：起网关、起 Agent、跑单次任务、看日志、打开控制台 |
| `test.txt` | 示例设定文件（会被当作角色设定上传） |

---

## 快速开始

1. 启动网关：双击 `panel.bat`（会优先连接已运行的网关，连不上就自动启动），或 `start.bat` / `launcher.bat` 选 1
2. 浏览器打开 DeepSeek 网页，**新建一个对话**
3. 打开油猴面板，点「启动」，确认状态为已连接
4. 客户端配置：
   - Base URL：`http://127.0.0.1:8788/v1`
   - API Key：`sk-webds`
   - Model：`deepseek-web`
5. 自测：`python test_chat.py`，或直接看控制台的状态卡与日志
6. 出问题先跑 `python doctor.py`（或 `launcher.bat` 选 7），按提示处理

---

## Tk 状态控制台（panel.py）

双击 `panel.bat`，或 `launcher.bat` 选 6。面板是网关的客户端：

- **自动连接**：先请求 `GET /status`；连不上就启动 `server.py` 子进程（关闭面板时可选一并停止）。
- **状态卡**：服务（地址/运行时长）、浏览器桥（在线/离线/心跳）、当前任务（阶段/字数/耗时）、上下文（tokens/百分比/压缩次数）、队列与会话、设定与工具。
- **控制按钮**：重载设定、重置同步、压缩上下文、取消当前（无活动任务时自动置灰）、自动压缩开关 + 阈值、打开网页、复制 API、打开日志目录。
- **任务阶段**：构建 / 排队 / 已领取 / 生成中 / 完成 / 失败 / 已取消。
- **日志台**：级别多选（DEBUG/INFO/WARN/ERROR）、来源、标签、关键词；来源和标签下拉框会自动收集实际出现过的值；底部显示各级别条数；「仅错误」一键切换。支持暂停、清空、导出 JSONL/CSV、自动滚动；选中一行查看完整 JSON 并复制。
- **快捷键**：`Ctrl+L` 搜索、`Ctrl+K` 清空、`F5` 刷新状态。
- 设置（主机/端口/Key/窗口大小/筛选条件/压缩阈值）保存在 `panel_settings.json`。

控制接口（面板也在用，可脚本直调，均校验 Key）：

| 接口 | 说明 |
| --- | --- |
| `GET /status`、`GET /v1/status` | 返回状态快照：版本、运行时长、桥在线、任务、上下文、设定、工具、同步、统计 |
| `POST /control` | `{"action":"reset"}` / `reload_role` / `compact` / `cancel` / `config`（`ctx_auto`、`ctx_trigger`）/ `clear_logs` / `status` |
| `GET /bridge/cancel?job=<id>` | 油猴桥长轮询取消信号：取消后立即 200，8 秒无取消返回 204 |

### 结构化日志

所有组件（server / bridge / agent / panel）都写同一个 `events.jsonl`，每行一条 JSON：

```json
{"v":1,"seq":12,"ts":1763...,"time":"2026-11-22 14:30:00.123",
 "lvl":20,"level":"INFO","source":"bridge","action":"chat.reply",
 "tags":["job","reply"],"message":"网页回复 ...","attrs":{"job":"abcd1234","content_chars":42},
 "pid":1234,"thread":"Thread-2"}
```

- 字段：时间（毫秒）、级别、来源、行为、标签、属性、进程、线程；属性里的长文本会截断到 4000 字。
- 文件超过 8MB 自动轮转到 `events.jsonl.1`；进程内保留最近 5000 条。
- 可调：`DS_LOG_FILE`（日志路径，server 与 panel 需一致）、`DS_LOG_MAX_BYTES`、`DS_LOG_MEMORY`。
- `server.log` 仍保留人读版本，`events.jsonl` 用于筛选和详情。
- 网关收到 `SIGTERM` / `Ctrl+C` 会走优雅停机，并在日志里记录停止原因和运行时长。

---

## 接口模拟：tools / function calling、usage、失败重试

网关对外就是一个 OpenAI 兼容接口，v0.5 起补齐了和真实 API 的几处差异：

**tools / tool_calls（function calling）**

请求里带 `tools`（或旧版 `functions`）时：

1. 工具定义整理成 `tools.txt` 附件交给网页，并约定调用格式 `<tool_call>{"name": ..., "arguments": {...}}</tool_call>`。同一组工具在同一个网页对话里只上传一次；工具变了、换了新对话（含上下文压缩）才会重传。
2. 网页回复里的 `<tool_call>` 被转成标准 `tool_calls`（`finish_reason: "tool_calls"`，`arguments` 是 JSON 字符串，支持一次多个调用）。标记之前的文字保留在 `content`。
3. 客户端回灌的 `role: "tool"` 消息会被标上工具名（`【工具结果 get_weather】…`），网页才知道这是哪次调用的返回。
4. 流式时 `<tool_call>` 不会漏进正文：标记之前的文字照常流出，工具调用在结束时按 OpenAI 流式格式（先 id/name，再 arguments）下发。
5. `tool_choice: "none"` 不启用工具；`"required"` 或指定函数时，会在提示末尾要求本轮必须调用。
6. 回复里的 JSON 解析不出来、或调用了不存在的工具名时，按普通文字返回，不会让客户端拿到坏结构。

这是靠提示词约定出来的模拟：能不能稳定输出合格的 `<tool_call>` 取决于网页模型，复杂 schema 或工具特别多时可能偶尔偏离。

**usage**：`usage` 不再恒为 0。`prompt_tokens` 是当前网页对话的累计上下文估算，`completion_tokens` 是本次输出估算（流式需 `stream_options.include_usage`）。都是按字数粗估，不是网页真实计数。

**取消当前任务**：面板点「取消当前」（或 `POST /control {"action":"cancel"}`）后，服务端立刻结束本轮等待，并在日志里记一条 `job.cancel`。油猴桥在任务执行期间会用长轮询挂着 `GET /bridge/cancel?job=<id>`，一旦取消就：先 abort 拦到的 fetch/XHR 流，再点网页的「停止生成」按钮，最后回传 `canceled`；客户端会收到 `type: "canceled"` 的错误并以 `[DONE]` 结束。取消的任务不会被当作正常回复缓存，重试会重新发送。

**失败后重试是安全的**：任务没被网页领走就失败（油猴桥掉线、超时）时，网关会回退同步状态并作废该任务，客户端用同样的消息重试会被**原样重发**，不会被当成“没有新消息”、不会命中上一次的回复缓存，也不会因为残留的旧任务让网页收到两遍。已经被网页领走的任务不回退（消息可能已送达，重发会重复）。

`DS_PICK_TIMEOUT`（默认 20）：油猴桥多久没来领任务算超时，单位秒。

---

## 上下文压缩 / 自动新对话

网页对话的上下文有上限，聊久了会被要求新开对话。网关现在会自己处理：

1. 网关持续估算当前网页对话的 token（含设定、摘要附件、所有收发内容）。
2. 下一条请求发出前，如果估算会达到阈值（默认 **90000**），先在**当前对话**里让模型写一份交接摘要。
3. 油猴脚本点「开启新对话」，把 `role.txt`（设定）、`context_summary.txt`（摘要，走附件）和客户端原来的 system 指令（agent 的 `>>` 协议）灌进新对话。
4. 再把你原本那条消息发过去。客户端的消息序列不变，只会多看到一条 `⟳` 提示。

四种情况：

| 情况 | 处理 |
| --- | --- |
| 同一场对话聊长了 | 写摘要 → 新对话 → 灌入摘要 → 继续 |
| 网页没返回有效摘要 | 用网关记录的最近对话原文节选兜底，照样换新对话 |
| 客户端自己从头开始（如 agent 开新任务）且网页上下文已超 | 不带摘要，只换干净的新对话 |
| 开新对话失败（找不到按钮等） | 返回明确错误，摘要已存到 `last_summary.txt`，可手动换对话 |

环境变量（在 `start.bat` 里 `set` 即可）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DS_CTX_TRIGGER` | 90000 | 估算 token 达到多少触发压缩。网页版上限约 128K，估算有误差，别设太贴近 |
| `DS_CTX_AUTO` | 1 | 设为 0 关闭自动压缩（仍可手动 `/compact`） |
| `DS_SUMMARY_MAX` | 8000 | 摘要附件最大字数 |

管理接口（Key 同网关）：`GET /ctx/status` 查看当前估算，`POST /ctx/compact` 立即压缩并换新对话。`test_chat.py` 里对应 `/ctx` 和 `/compact`。

注意：token 是按字数粗估（中文约 0.7 token/字），不是网页真实计数，所以阈值要留余量。网页端新对话可能会把「深度思考 / 联网搜索」开关重置为默认，如有需要请在设置里固定。

---

## 自测：test_rollover.py / test_api.py / test_agent.py

```bash
python test_rollover.py
```

不需要浏览器、不需要真实网页。脚本会在临时目录拉起一个阈值很小的 `server.py`，再用一个「假油猴桥」线程扮演网页，逐项断言网关发给网页的任务序列。每次运行自动挑空闲端口，不会占用 8788，也不会碰你的 `test.txt` 和 `server.log`。

| 场景 | 验证点 |
| --- | --- |
| 1 正常压缩 | 超阈值后依次出现「摘要任务 → 开新对话任务（带 role.txt + context_summary.txt）→ 原消息任务」；客户端拿到的是原消息的回复；响应带 `ds_notice`；估算值回落 |
| 2 网页摘要为空 | 提示改用本地节选；节选作为附件灌进新对话，且包含最近的用户消息 |
| 3 客户端新话题 | 只有 1 个要求开新对话的任务，没有摘要任务 |
| 4 agent 风格 | 带 system 指令的对话触发压缩；新对话首条消息含原 system 指令；`X-No-Role` 时不附带设定 |
| 5 流式 | `ds_notice` 先于正文到达，以 `[DONE]` 正常结束，同样是三个任务 |
| 6 开新对话失败 | 返回 502，提示里说明摘要在 `last_summary.txt`；失败后估算值不被错误清零 |
| 手动 | `POST /ctx/compact` 产生「摘要 + 新对话」两个任务 |

通过时最后输出「全部通过」，任一断言失败以非 0 退出。

另外三个同样零依赖：

```bash
python test_api.py      # tools/tool_calls、usage、tool_choice、失败回退重发、/status、/control、取消任务（含排队取消与 canceled 回传）
python test_agent.py    # 命令解析、write 多行块、edit（唯一性/原子性/CRLF/非UTF-8）、网关重试
python test_panel.py    # dslog 字段/过滤/Tailer/清空，server.status_snapshot() 字段
```

`test_api.py` 的场景：

| # | 验证点 |
| --- | --- |
| 0 | 角色设定不会误选压缩时写出的 `last_summary.txt` |
| 1 | 带 `tools` → 工具以 `tools.txt` 附件交给网页；`<tool_call>` 转为标准 `tool_calls`；`usage` 非 0 |
| 2 | 回灌工具结果带上工具名；工具没变不重复上传 |
| 3 | 工具列表变化 → 重新上传 |
| 4 | 流式：标记被拆成多段也不漏进正文；`tool_calls` 的 id/name/arguments 正确拼出；`include_usage` |
| 5 | 流式：普通文字里的 `<` 不被误扣 |
| 6 | 坏 JSON、未知工具名 → 按普通文字返回 |
| 7 / 8 | `tool_choice` 为 `none` / `required` |
| 9 | 桥掉线、任务没被领走 → 重试原样重发，网页只收到一次，不命中旧缓存 |
| 10 | 桥回传接口（`/bridge/chunk|done|log|reset`）不带 Key / 错误 Key → 401 |
| 11 | `/status` 鉴权与字段；`/control` 的 config / reload_role / reset / 未知动作 / 鉴权 |
| 12 | 取消任务：无任务时 `ok=false`；先挂长轮询再取消，`/bridge/cancel` 立即返回；流式以 `canceled` + `[DONE]` 结束；结束后再查返回 204 |
| 13 | `/bridge/done` 带 `canceled=true` 不会提前唤醒客户端；随后取消仍以 `canceled` 结束 |
| 14 | 取消排队未领取的任务 → 客户端 499 + `canceled`，同步状态回退；重试时消息原样重发一次 |

**覆盖不到的部分**：假桥不会操作真实页面，所以油猴脚本里「找到并点击开启新对话 / 停止生成按钮」只能在真实网页上手动验证——启动后用 `test_chat.py` 的 `/compact` 触发一次，观察网页是否切到新对话；再发一个长请求，在面板点「取消当前」，观察网页是否停止生成。

---

## test_chat.py 用法

```bash
python test_chat.py                  # 连续对话模式
python test_chat.py 你好             # 单次提问（流式）
python test_chat.py 你好 --think     # 单次提问，显示思考过程
python test_chat.py 你好 --no-stream # 单次提问（非流式）
```

连续模式打开后会**先上传角色设定 txt（第0轮）并显示这一轮回复**，回复到齐后才出现 `你>` 输入提示；之后只发送新增的用户内容。命令：`/think` 切换思考显示、`/ctx` 查看上下文估算、`/compact` 立即压缩并换新对话、`/clear` 清空本地历史、`/exit` 退出。

---

## agent.py 用法

```bash
python agent.py "看一下当前目录有哪些文件"
python agent.py --auto "在 t.txt 里写 hello"      # 写入/执行不逐条确认
python agent.py                                  # 交互模式，/exit 退出
```

常用参数：

| 参数 | 说明 |
| --- | --- |
| `--workdir` | 工作目录，默认 `agent.py` 所在目录 |
| `--steps` | 最大步数，默认 12 |
| `--auto` | 自动批准所有 `write` / `edit` / `run`（执行中按 `a` 也能开） |
| `--base` `--key` `--model` | 覆盖网关地址与凭据 |

模型每轮只输出一条命令（`write`/`edit` 的多行块算一条），Agent 执行后把结果作为**一条新消息**回灌：

```
>> list <路径>
>> readrange <路径> [起始行-结束行]   # 只读一段，行号从 1 开始
>> readupload <路径>                 # 整份上传给网页，只回传开头 40 行
>> write <路径> :: <内容>            # 换行写成 \n，会覆盖原文件
>> run <命令>                        # 默认 60 秒超时
>> run <秒> :: <命令>                # 自己定超时，最大 1800 秒
>> done <最终答复>
```

```
>> write <路径> <<EOF                # 多行内容/代码：下面原样写正文，不用转义，单独一行 EOF 结束
>> edit <路径> <<EOF                 # 精确修改一小段（SEARCH/REPLACE 块）
<<<<<<< SEARCH
原文（照抄，含缩进，必须在文件中唯一）
=======
新内容（留空表示删除这几行）
>>>>>>> REPLACE
EOF
```

- `write` 块里的内容原样写入（`\n` 之类字面量不会被转义），块里即使有 `>>` 开头的行也不会被当成命令；模型漏写 `EOF` 时取到回复末尾。旧的单行 `::` 写法照常可用。
- `edit` 每个 SEARCH 必须在文件里**恰好出现一次**（找不到/出现多次会告诉模型并要求先 `readrange` 核对，不会乱改）；一条 `edit` 里有多个块时**全部成功才落盘**；保持原文件的换行风格（CRLF 的 `.bat` 不会被改坏）；非 UTF-8 文件拒绝修改。
- 网关暂时不可用（桥掉线 / 桥没领取任务 / 上一轮没结束）时，Agent 自动等 5 秒重试，最多 3 次；其它错误（网页生成到一半失败）不自动重试，避免网页收到两遍。

`readrange` 与 `readupload` 由模型自己挑：看局部用前者，要通读整份文件用后者。`readupload` 上限 100MB、只收文本类文件（`.zip` 等会提示改用 `readrange`）。安装、下载这类慢命令写成 `run 600 :: ...`，模型会按预估自己给足时间。

---

## 注意事项

- **一次只能用一条网页对话**。跑 `agent.py` 期间不要同时用 Trae 调同一个网关，否则两边历史会互相踩。
- 跑完 agent 再回 Trae 前，建议在网页点「开启新对话」，避免残留的执行历史干扰角色模式。（上下文超阈值时网关会自动换，但没超就不会。）
- 目录里的 txt 会被当作角色设定自动上传（优先 `roleplay_prompt.txt`，否则取最近修改的 txt；压缩时写出的 `last_summary.txt` 会被排除）。`agent.py` 会带 `X-No-Role` 头跳过这一步。
- 修改设定文件后，在控制台点「重载设定」即可生效（也可重启 `server.py`）。
- 启动前确认没有旧实例占用 `8788`，端口冲突时服务会直接退出。
- `run` 默认 60 秒超时，可用 `run <秒> :: <命令>` 加大（上限 1800 秒），超时会强杀整棵进程树；`pause` / `set /p` 之类交互输入会被自动跳过。
- 交互模式下按 `Ctrl+C` 中止当前任务，正在跑的命令会连子进程一起杀掉，回到输入提示。
- 更新了 `deepseek_bridge.user.js` 后，需要在油猴里重新替换脚本并重新点「启动」。**v0.4 的自动新对话依赖新版脚本**，不更新的话压缩会因为没有新对话动作而失败。

---

## 常见问题

| 现象 | 处理 |
| --- | --- |
| 返回 503 | 网页没开对话页，或油猴面板没点「启动」 |
| 一直转圈不返回 | 网页端没回传，检查面板状态；网关侧 300 秒超时后会回落错误 |
| 返回空白 / 只有一两个字 | 重新点「启动」，或换一个新的网页对话 |
| 回复里夹带上一轮的回答 | 换用本版 `test_chat.py`，或检查客户端是否把 assistant 历史整段回传 |
| 第0轮没有内容 | 重新替换最新版油猴脚本并点「启动」 |
| 模型不肯输出 `>>` 命令 | 换新对话重跑；一轮只发一条消息，上下文越干净越稳 |
| 客户端报 500 | Base URL 少了 `http://` 前缀 |
| 提示「找不到开启新对话按钮」 | 网页侧边栏被折叠或改版；展开侧边栏重试，或改 `deepseek_bridge.user.js` 里的 `NEW_CHAT_LABELS` |

日志：`server.log` 是人读版；`events.jsonl` 是结构化版（时间/级别/来源/行为/标签/属性/进程/线程），可直接用控制台筛选，或按行解析 JSON。每次请求的收发、桥轮询、超时、压缩、控制操作都有记录。
