> [← 返回文档目录](../README.md) ｜ 终端界面（TUI）使用说明。

## 14 · 终端界面（TUI / CLI）

### 启动

```bash
python3 main.py tui   # 或兼容旧写法：python3 main.py cli
```

TUI 是守护进程的客户端：若后台守护进程未运行会自动拉起一个，随后通过
WebSocket 连接它提交任务、接收事件。退出 CLI **不会中断**正在执行的任务。
守护进程的管理见 [15 · 守护进程](15-守护进程.md)。

可选参数：

```bash
python3 main.py tui --model <模型> --provider <提供商ID> \
    --mode normal|minimal --conversation <对话ID> --no-color
```

输出默认是彩色文字。自动检测终端是否支持 ANSI 颜色；如需强制开启可设置环境变量
`FORCE_COLOR=1`，关闭可设置 `NO_COLOR=1` 或使用 `--no-color`。

输入区使用 **prompt_toolkit** 实现的 TUI（依赖见 `requirements.txt` 中的
`prompt_toolkit`）：命令补全菜单、输入历史、多行编辑、光标移动与清屏都由它负责，
不再手工读取按键并重绘终端，因此不会再出现转义序列残留、宽字符错位、中文输入法
冲突一类的问题。在管道 / 重定向等非 TTY 场景下会自动退回普通 `input()`。

### 输入约定

- 直接输入文字即发送一轮对话；消息里写 `$技能名` 可指定本轮加载的技能。
- 输入 `"""` 后回车进入多行编辑，再次单独输入 `"""`（或 `.`）结束并发送；
  多行编辑器里 `Enter` 换行，不会提前提交。
- 以 `/` 开头为命令；`/help` 显示命令清单，`/help <命令>` 显示单个命令用法。
- `Ctrl+C` 退出当前任务的**结果显示**（任务在守护进程后台继续）；`Ctrl+D` 或 `/exit` 退出 CLI，同样不影响后台任务。要真正停止任务请用 `/stop`。

### 输入区 TUI 与命令提示

在交互式终端里，输入 `/` 时 prompt_toolkit 会弹出补全菜单，**包含参数用法与解释**：

```text
❯ /tool
  /tools list                列出工具与启用状态
  /tools doc <工具名>         查看文档与参数
  /tools toggle <工具名> on|off
  Tab 补全  ·  ↑↓ 选择  ·  Enter 发送  ·  Esc 清空  ·  Ctrl+C 中断  ·  Ctrl+D 退出
```

- `↑` / `↓` 在候选间选择；`Tab` 把当前候选项补进输入行；`Esc` 清空当前行；
  `↑` / `↓`（菜单关闭时）翻阅历史，`Ctrl+R` 搜索历史，`Ctrl+L` 清屏。
- 继续输入参数会继续提示：例如 `/set ai.tep` 会提示 `ai.temperature <float>` 及当前值，
  `/provider ` 会列出 7 个子命令，`/tools toggle ` 会提示 `<工具名> on|off`。
- 单独输入 `/` 会打印完整帮助；输入未知前缀（例如 `/mod`）会列出相似命令及参数。
- 提示只在真实终端（TTY）中启用；管道输入保持普通 `input()` 行为。
  如需关闭可设置 `CLI_NO_SUGGEST=1`。

### 命令速查

Web UI 的功能都可以通过 `/` 命令完成：

| 分类 | 命令 |
|---|---|
| 会话 | `/new` `/list` `/open` `/close` `/title` `/delete` `/history` `/reset` `/show` `/changes` |
| 聊天 | `/mode` `/minimal` `/skills` `/answer` `/stop` |
| 模型 | `/providers` `/provider` `/models` `/model` `/use` |
| 设置 | `/settings` `/set` `/config` `/passwd` `/auth` `/websearch` `/workspace` `/theme` `/wizard` |
| 工具 | `/tools` `/mcp` |
| 提示词 | `/prompts` `/prompt` |
| 文件 | `/files` `/file` |
| 系统 | `/help` `/health` `/update` `/clear` `/exit` |

几个常用例子：

```text
/provider add                  # 新增 AI 提供商（交互式填写）
/models fetch                  # 拉取模型列表
/model agnes-3.0-flash         # 选择默认模型
/set ai.temperature 0.3        # 修改生成参数
/set tool_limits.max_rounds 40 # 修改工具轮数限制
/tools toggle execute_command off
/tools custom set api_base https://example.com
/skills use code-review        # 固定后续对话加载的技能
/workspace chat ./demo         # 仅当前对话使用独立工作区
/mcp add                       # 添加 MCP 服务器
/prompts add                   # 新增自定义系统 Prompt
/passwd                        # 修改 Web 登录密码
/update check                  # 检查新版本
```

工具给出的确认/追问会以彩色选项卡片显示，输入序号或文字即可回答；也可用
`/answer <回答>` 回答当前挂起的问题。

### 与 Web UI 的关系

CLI 与 Web UI 连接同一个守护进程，守护进程调用同一套后端模块
（`agent_runtime`、`config`、`conversation_store`、`tool_loader`、`skill_loader`、
`mcp_manager`、`git_update` 等），因此：

- 对话记录与 Web UI 共用 `chat/*.json`，`/list`、`/open` 可接续网页上的对话。
- 配置共用 `config.json`，修改立即生效；Web 端与 CLI 之间无需重启。
- 工具、技能、MCP、自定义 Prompt、系统提示词的构建规则完全相同。
- CLI 在本机运行，使用守护进程生成的 `.daemon_token` 认证，不需要 Web 登录；
  但 `/passwd`、`/auth` 可管理 Web 端登录凭据。
- 关闭 CLI 后任务仍在守护进程中运行；重新打开 CLI 用 `/open` 查看结果。
