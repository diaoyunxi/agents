# 概览

**项目**：Agents · 本地智能体工作台

一个用 Python 后端驱动的本地 AI Agent。Web 端只负责展示，所有真实能力（AI 调用、工具执行、MCP、配置、文件读写）都实现在后端。

## 进程模型

主进程（uvicorn）只负责连接、认证、配置、会话文件、事件广播与子进程监督；**每个对话由一个独立 agent 子进程执行**。AI 调用、429 指数退避、模型故障切换、工具执行、MCP 连接、技能选择与挂起提问全部在子进程内，主进程不再承担 agent 逻辑。

子进程按「跨平台 spawn」拉起（`subprocess.Popen`，Windows / macOS / Linux 均可用，不使用 `os.fork`）。每轮开始会把运行状态写入 `.worker_state/` 快照；进程异常退出后由监督器按指数退避自动重拉，新进程读快照从断点**自动续跑当前轮**（本轮内已执行的工具可能重复执行，这是自动续跑的已知代价）。详细见 [15 · 守护进程](15-守护进程.md) 与 `worker_supervisor.py`。

## 自动上下文压缩

`run_chat` 每轮请求模型之前，用 `context_compressor.py` 做**纯代码**裁剪（不调用模型做摘要、不引入 tokenizer）：当估算长度达到 `compression.context_window × trigger_ratio` 或 `compression.trigger_chars` 时，丢掉已被模型消费完的历史 tool result（保留 `tool_call_id` 占位以维持 function calling 配对）、折叠重复消息与重复工具输出、剥掉运行时反复注入的固定模板（idle 续推提醒、工具结果包装行、解析错误指南、工作区目录清单、多模态 base64 图片）。压缩后的上下文才写进续跑快照，因此崩溃重拉不会把旧的大上下文带回来。长度按 `字符数 // 4` 近似 token，是触发估算而非精确计数。详见 [05 · 配置说明](05-配置说明-config-json.md)。

## 原文前言

# Agents · 本地智能体工作台

一个用 Python 后端驱动的本地 AI Agent。Web 端只负责展示，所有真实能力（AI 调用、工具执行、MCP、配置、文件读写）都实现在后端。

- 监听端口：`6573`（可在 `config.json` 中修改）
- 访问地址：<http://localhost:6573/>
- 默认账号：`root` / `root`（首次登录后可在设置页修改）
