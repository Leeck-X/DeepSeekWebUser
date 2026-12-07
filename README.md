# DeepSeekWebUser

把 DeepSeek 网页/官方 API 变成可自由调用的接口与工具集。三个子项目：

| 目录 | 项目 | 说明 |
|---|---|---|
| `bridge/` | DeepSeek Web → OpenAI 网关 v0.9.1 | 本地网关 + 油猴桥，把 chat.deepseek.com 包装成 OpenAI 兼容接口（流式/取消/上下文压缩/工具调用），17 文件、155 条测试 |
| `qqbot/` | QQ 机器人状态笔记本 | OneBot v11 + 官方 API；纯工具式状态数据库：AI 自主增删改查、范围分 global/user/scene、数值随时间现算（断电可推断）、滑动窗口+情节摘要记忆 |
| `dsapp/` | DS 口袋（安卓单人聊天 App） | 单文件 HTML，直连官方 API（已验证 CORS）、流式聊天、文件上传、上下文缓冲率、余额与日志 |

各子目录内含自己的 README 与零依赖测试。
