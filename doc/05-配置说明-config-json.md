> [← 返回文档目录](../README.md) ｜ 本分册由 `README.md` 的「配置说明（config.json）」章节拆分而来。

## 配置说明（config.json）

程序启动时读取，运行期间被外部修改会自动热加载（2 秒内生效），通过设置页修改会立即写盘并备份到 `.config_backups/`。

| 字段 | 说明 |
| --- | --- |
| `server` | `host`、`port`、`workspace`（默认工作区根目录；对话页可为每轮对话临时覆盖） |
| `auth` | `enabled`、`username`、`password`、`setup_done` |
| `providers` | 多个 AI 提供商：`name`、`base_url`、`api_key`、`models`、`default_model`、`headers`、`model_type_overrides`（`{模型ID: 类型}`，手动覆盖类型）、`fallback_models`（有序故障切换模型 ID 列表）、`fallback_initialized`（是否已自动填充过故障切换列表）、`fallback_custom`（列表是否被手动编辑；为 true 时不再被自动填充覆盖） |
| `ai` | `active_provider_id`、`active_model`、`max_tokens`、`temperature`、`timeout`、`max_retries`（429 退避的总尝试次数，含首次；耗尽后触发故障切换） |
| `tool_limits` | 工具调用限制：`enabled`、`max_calls_per_round`、`max_total_calls`、`max_rounds`、`allowed_tools`、`denied_tools`、`require_confirmation` |
| `tool_toggles` | 工具允许开关：`{工具名: true/false}`，缺省视为启用；`false` 时该工具不出现在提示词和 function calling schema 中，调用会被拒绝。MCP 工具同样适用（键为 `mcp__服务器名__工具名`） |
| `custom` | 自定义配置：任意键值字典，可被工具代码通过 `loader.get_custom_config()` 读取，用于工具行为参数（如默认大小、超时、密钥等） |
| `custom_prompts` | 用户自定义 Prompt 列表：`id`、`name`、`content`、`enabled`；已启用项按顺序追加到 System Prompt，缺省兼容为空列表 |
| `mcp_servers` | MCP 服务器：`name`、`command`、`args`、`env`、`cwd`、`enabled` |
| `web_search` | 联网搜索：`provider`（duckduckgo/brave/tavily）、`api_key`、`max_results`、`timeout` |
| `ui` | `theme`；`browser`（`embedded` 内置轻量 WebView 窗口 / `system` 显式回退系统浏览器 / `none` 不弹窗，默认 `embedded`）；`window`（`width`、`height`、`title`）。无图形界面或缺少运行库时只打印 URL，不回退系统浏览器 |
| `worker` | 每对话子进程：`idle_ttl`（空闲回收秒数，默认 600）、`max_restarts`（连续崩溃重拉上限，默认 5）、`restart_backoff`（重拉退避基数秒，默认 1.0，按 1/2/4/8/16… 递增）、`restart_cap`（单次退避上限秒，默认 60） |
| `vault` | 密钥栏列表：`id`、`key`（键名）、`enabled`、`enc_key`/`iv`/`ciphertext`（加密后的值）。请通过设置页「技能与提示词 → 密钥栏」管理，不要手工编辑密文；公开配置视图只返回键名与 `has_value` |
| `compression` | 代码式上下文压缩：`enabled`（默认 true）、`context_window`（设定的上下文长度，估算 token，默认 128000）、`trigger_ratio`（占比阈值，默认 0.8，与 context_window 相乘）、`trigger_chars`（绝对字符阈值，0=关闭；两个阈值任一命中即触发）、`keep_recent_tool_rounds`（保留最近几轮工具结果全文，默认 2）、`max_output_chars`（单条工具输出上限，默认 2000）、`dedupe`（折叠重复消息/重复输出，默认 true）、`min_gain_ratio`（收益低于此比例则不改写，默认 0.05） |

### 密钥栏的行为与边界

- 值用随机 key/iv + AES-CBC 加密（缺 `cryptography` 时退回 XOR），密文与密钥材料同存 `config.json`：防肉眼直读，不是硬件级保密，仍需靠文件权限保护。
- 替换只认整值精确匹配的 `|KEY|`；`\|KEY\|` 表示字面量 `|KEY|`，去掉转义后不再替换。键名可用字母、数字、下划线、点、连字符，最长 64 字符，同名忽略大小写，最多 50 项，值最长 4096 字符。
- 真实值只在传给工具的那一刻出现：事件流、会话文件、`.worker_state/` 续跑快照里都是占位符；工具输出若原样回显真实值会被换回占位符（长度 <4 的值不脱敏，变换过的值覆盖不到）。
- 每次工具派发前重读配置，改值/启停/删除后下一次调用即生效；引用未配置或停用的键会拒绝本次调用，并给出只含键名的可用占位符列表。
- 已启用键名会自动注入 System Prompt 的用法说明（只列键名，绝不含值）；极简模式不注入。

### 自动压缩的行为与边界

- 触发时机：`run_chat` 每轮请求模型之前；压缩是**原地替换** `messages`，不额外发起任何模型请求，因此不影响 429 退避、故障切换与工具执行次数。
- 丢已消费结果：历史轮次 `role=tool` 消息的 content 换成占位，但**保留 `role` 与 `tool_call_id`**（删掉会被 OpenAI 接口拒绝）；正文调用路径的「[工具执行结果]」块同理。最近 `keep_recent_tool_rounds` 轮保留全文（只截断超长输出、剥 base64 图片）。
- 去重：完全重复的消息折叠；带 `tool_calls` 的 assistant 与最后一条用户输入永不删除。
- 剥固定模板：idle 续推提醒整条删除，工具结果块的包装行/解析错误指南删掉，system 末尾的工作区目录清单替换为一行占位（模型可调用 `list_dir` 重新查看），多模态 `image_url` 的 base64 剥掉。
- 长度按 `字符数 // 4` 近似 token（中英文混合的粗略值），不是精确窗口计数；真正的硬上限仍由模型接口决定。建议按所用模型窗口调整 `context_window`，例如 `/set compression.context_window 32000`、`/set compression.trigger_ratio 0.7`，或直接设绝对阈值 `/set compression.trigger_chars 60000`。
- 压缩后会广播一条 `limit` 事件（Web/CLI 显示一行提示），并把统计写进 `.worker_state/` 快照；收益低于 `min_gain_ratio` 时不改写上下文。
- 代价：被压缩的历史工具结果只剩占位，模型无法再回看原文；需要原文时应重新调用工具。

### 模型类型（model_type）

模型列表（`provider.models`）里每一项带一个 `type` 字段，是程序按「模型 ID + 提供商类型」自动识别出的能力类型。识别命中后，请求时走不同的 API 端点与请求体：

| 类型 | 请求端点 | 说明 |
| --- | --- | --- |
| `text_generation` / `translation` / `text_classification` | `POST /chat/completions` | 对话/生成格式；翻译可只给 `{text, source, target}` |
| `text_embedding` | `POST /embeddings` | 文本 → 向量 |
| `text_to_image` | `POST /images/generations` | 文本 → 图片（base64 / URL） |
| `image_to_text` / `image_classification` | `POST /chat/completions`（多模态 `image_url`） | 图片 + 问题 |
| `automatic_speech_recognition` | `POST /audio/transcriptions`（multipart） | 音频 → 文本 |
| `text_to_speech` | `POST /audio/speech` | 文本 → 音频 |
| `voice_activity_detection` | 透传 provider 自定义端点 | 非标准，需显式配置 |

- 自动识别规则见 `ai_client.py` 的 `_MODEL_TYPE_RULES`（正则匹配模型 ID，先命中先用；未命中默认 `text_generation`）。
- 若识别不准，可在 `provider.model_type_overrides` 里按模型 ID 手动指定类型，或点设置页模型列表中的类型徽章修改。
- 也可在设置页点「AI 校正分类」：把模型名批量发给当前默认模型，提示词要求「只输出类别、不输出多余内容、不确定不输出」；结果按「提供商类型 + 模型 ID」缓存到 `<程序目录>/.model_type_cache.json`，后续直接复用。手动覆盖始终优先，AI 结果不会改写它。
- 非对话类型的一次推理调用入口：`POST /api/providers/{pid}/invoke`（`ai_client.model_inference` 按类型分发）。
- 针对某模型按类型做连通性探测：`POST /api/providers/{pid}/test`，body 带 `{model, model_type?}`。

### 故障切换模型（fallback_models）

- 设置页「模型与默认」右侧列表：首次获取模型列表时自动填入全部文本模型（`text_generation` / `translation` / `text_classification`），可用 ↑ ↓ 调整顺序、添加任意模型 ID 或删除；这些操作只改该列表，不影响左侧模型总列表与默认模型。
- 对话中当前模型 429 退避耗尽（尝试次数由 `ai.max_retries` 决定）或返回非 200 时，自动切换到列表下一个模型重试；列表走完仍未成功才报错。切换只作用于本次运行，不写回默认模型。前端会显示 `model_switched` 事件提示。

### gui_runtime（实时桌面模式）

| 键 | 说明 |
|---|---|
| `enabled` | 功能开关，默认 `false`；设置页「工具与限制 → 实时桌面模式」可改，立即生效 |
| `profile` | `real`（真机适配器）/ `mock`（空实现装配自检） |
| `services` | 槽位服务地址映射，默认 `{}`；键为 `spec/slots.yaml` 里声明 `service_adapter` 的槽名，值为 `{ base_url, model?, api_key?, timeout? }` |

`services` 是地址注入口，不是规格：设置页「槽位服务地址」逐槽填 OpenAI 兼容服务地址、
模型别名、超时与 API Key，另有「测试连接」（`gui.test`，探活 `/v1/models`）和「清除密钥」。
留空则该槽保持默认适配器并显式降级；配了地址的槽在下次启动模式时换装服务适配器，
**运行中改地址/密钥也会立即重新装配该槽**（`config.put` 后同步到已启动会话，适配器每次调用
重读配置），无需重启进程。单槽提交合并进已存配置，不会覆盖其它槽。
`api_key` 不回显，设置页留空即不修改，`clear_api_key` 可显式清除；`timeout` 限定 1~120 秒。
槽名、能力声明、坐标约定与连续流要求仍由 `spec/` 契约校验，非法槽名或地址会被 `config.put` 拒绝。
主干服务产出的动作块经 `gui.plan` 下发并逐个过唯一闸；未配置服务地址时回退主程序 AI 提供商。

装配规则、动作空间、坐标约定、权限策略、时延预算、轨迹格式不在 `config.json`，由版本化 `spec/` 契约目录提供，代码只读契约并在启动时 fail-fast 校验。详见 [16 · 实时桌面模式](16-实时桌面模式.md)。
