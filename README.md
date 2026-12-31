# Agents · 本地智能体工作台

一个用 Python 后端驱动的本地 AI Agent。Web 端只负责展示，所有真实能力（AI 调用、工具执行、MCP、配置、文件读写）都实现在后端。服务端口就绪后由程序自带的轻量 WebView 窗口显示页面（不使用系统默认浏览器）；无图形界面时只打印访问地址。

**进程模型**：主进程只做连接、配置、会话与事件广播；每个对话由一个独立 agent 子进程执行（AI 调用、退避、故障切换、工具、MCP 全在子进程）。子进程异常退出会自动重拉，并凭每轮状态快照从断点续跑。详见 [00 · 概览](doc/00-overview.md) 与 [15 · 守护进程](doc/15-守护进程.md)。

**自动压缩**：上下文达到设定长度或占比时，用纯代码丢掉已消费完的 tool result、折叠重复输出、剥离固定模板，不额外调用模型；阈值与保留轮数可在 `compression.*` 配置（`/set` 可改）。详见 [05 · 配置说明](doc/05-配置说明-config-json.md)。

**密钥栏**：设置页「技能与提示词 → 密钥栏」管理加密存放的键值对；模型在工具参数里写 `|键名|`，执行工具前才替换成真实值，真实值不进模型上下文、事件流、会话文件与续跑快照。只做整值精确匹配，字面量写 `\|KEY\|`。详见 [00 · 概览](doc/00-overview.md) 与 [05 · 配置说明](doc/05-配置说明-config-json.md)。

> 本文件为文档目录；全部说明文档统一存放于 `doc/`。

## 文档目录

- [00 · 概览](doc/00-overview.md)　`本文档总述`
- [01 · 快速开始](doc/01-快速开始.md)
- [02 · 目录结构](doc/02-目录结构.md)
- [03 · 界面](doc/03-界面.md)
- [04 · 自动更新](doc/04-自动更新.md)
- [05 · 配置说明（config.json）](doc/05-配置说明-config-json.md)
- [06 · 内置工具](doc/06-内置工具.md)
- [07 · 添加一个工具](doc/07-添加一个工具.md)
- [08 · 添加一个技能](doc/08-添加一个技能.md)
- [09 · 工具调用协议](doc/09-工具调用协议.md)
- [10 · 结束协议](doc/10-结束协议.md)
- [11 · MCP](doc/11-MCP.md)
- [12 · 安全说明](doc/12-安全说明.md)
- [13 · 按硬件自动启用](doc/13-按硬件自动启用.md)
- [14 · 终端界面 TUI / CLI](doc/14-CLI.md)　`新增·python3 main.py tui（别名 cli）`
- [15 · 守护进程](doc/15-守护进程.md)　`新增·任务在后台常驻执行，CLI/WebUI 只连接`
- [api](doc/api.md)　`新增·代码可感知点`
- [19 · 设计系统](doc/19-设计系统.md)　`Claude 暖调 × 液态玻璃 · 浅/深主题一键切换`

> `tools/*/tools.md` 与 `skills/*.md` 是运行时由加载器读取的资源文件，保留原位，不属于文档分册。

## 保留原位的文档与资源

- [skills/code-review.md](skills/code-review.md)
- [skills/new-feature.md](skills/new-feature.md)
- [tools/ask_followup_question/tools.md](tools/ask_followup_question/tools.md)
- [tools/computer_use/tools.md](tools/computer_use/tools.md)
- [tools/delete_file/tools.md](tools/delete_file/tools.md)
- [tools/execute_command/tools.md](tools/execute_command/tools.md)
- [tools/list_dir/tools.md](tools/list_dir/tools.md)
- [tools/preview_url/tools.md](tools/preview_url/tools.md)
- [tools/read_file/tools.md](tools/read_file/tools.md)
- [tools/read_rules/tools.md](tools/read_rules/tools.md)
- [tools/replace_in_file/tools.md](tools/replace_in_file/tools.md)
- [tools/search_content/tools.md](tools/search_content/tools.md)
- [tools/search_file/tools.md](tools/search_file/tools.md)
- [tools/send_message/tools.md](tools/send_message/tools.md)
- [tools/stop/tools.md](tools/stop/tools.md)
- [tools/task/tools.md](tools/task/tools.md)
- [tools/todo_write/tools.md](tools/todo_write/tools.md)
- [tools/update_memory/tools.md](tools/update_memory/tools.md)
- [tools/web_fetch/tools.md](tools/web_fetch/tools.md)
- [tools/web_search/tools.md](tools/web_search/tools.md)
- [tools/write_to_file/tools.md](tools/write_to_file/tools.md)

## 打包与 CI

- `windows.yml`：Windows 安装式 exe，amd64 / arm64
- `linux-deb.yml`：Linux 桌面应用 DEB，amd64 / arm64
- `android-apk.yml`：Android ARM APK，arm64-v8a / armeabi-v7a（见 [doc/17](doc/17-安卓ARM-APK打包.md)）
- `ci.yml`：单元测试

Windows exe 与 Linux DEB 都从应用菜单 / 快捷方式启动，自带窗口显示 Web UI，
不是只起服务；形态与依赖见 [doc/18-桌面应用打包.md](doc/18-桌面应用打包.md)。

## 实时桌面模式

对话页可打开的全双工「看/说/做」模式（默认关闭）：持续屏幕/音频上行与动作下行重叠、双通道抢占、唯一权限闸与字段级状态黑板。装配规则在 `spec/` 契约目录，代码只读契约；真机采集与执行器作为适配器接入，空实现也能跑 conformance。运行时会弹「正在进行」窗口（网页端浮层 / 桌面端透明置顶 overlay），并把 AI 动作的 begin/delta/ready 目标与轨迹高亮显示。设置页还能按槽填入 OpenAI 兼容服务地址（`gui_runtime.services`），槽名由契约给出、地址不进契约文件。详见 [doc/16-实时桌面模式.md](doc/16-实时桌面模式.md) 与 [验收报告](doc/gui-conformance-report.json)。

---

> 文档与代码一致性按 `doc/` 各分册核对；实现以仓库源码为准。
