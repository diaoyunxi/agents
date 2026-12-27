# 17 · 安卓 ARM APK 打包

新增的第三条打包 CI：`.github/workflows/android-apk.yml`，产出 **ARM 架构的 APK 文件**，
与 Linux DEB（amd64/arm64）、Windows（amd64/arm64）并列。

## 形态与选型

用 **python-for-android (p4a) 的 `webview` bootstrap**，经 buildozer 交叉编译：
APK 自带与目标架构一致的 Python 运行时和项目源码，Java 侧 WebView 加载本机
`http://127.0.0.1:6573/` 的 Python Web 服务。不引入 SDL2 / Kivy 原生图形栈，
也不需要桌面版的内置轻量窗口（`ui.browser=none`、`AGENTS_NO_BROWSER=1`）。

- 两条架构线（`matrix`）：`arm64-v8a`（主流 64 位 ARM）与 `armeabi-v7a`（32 位 ARM）。
- 目标 API 35，最低 API 21；`android.accept_sdk_license = True`。
- 版本号：push 为 `0.1.0+dev.<sha8>`，`v*` tag 用 tag 去掉 v；产物名
  `agents-<version>-android-<arch>.apk`，上传为 artifact `agents-android-<arch>`，
  打 tag 时附加到 Release。
- 触发：push master / PR / 手动；`workflow_dispatch` 可单独重跑。

## 目录与关键文件

| 文件 | 职责 |
|---|---|
| `android/buildozer.spec` | p4a 配置：webview bootstrap、`--port=6573`、架构、权限、精简 requirements |
| `android/prepare.py` | 构建前组装 `android/app/` 私有目录：复制仓库源码与 `web/` 静态资源，写入 Android 专用 `main.py`、连接页模块与默认 `config.json` |
| `android/connect.py` | 连接页与 `ConnectApp`：URL 校验/保存、WebView 导航远端、本机后端透传 |
| `android/app/` | 运行时产物（已忽略）；p4a 把它解压到设备内部存储，可写 |
| `.github/workflows/android-apk.yml` | CI：环境、缓存、组装、构建、诊断、上传 |

`prepare.py` 排除 `.git` / `.github` / 测试 / 运行时缓存 / `spec/fixtures`，
只收 `py,html,js,css,json,yaml,md,png,jpg,svg,txt,ico,woff2` 等扩展名；
默认 `config.json` 关闭实时桌面模式、不开任何窗口、工作区设为程序目录。

**arch 覆盖**：buildozer 支持 `$SECTION_TOKEN` 环境变量覆盖 spec 项，
CI 用 `APP_ANDROID_ARCHS` 把 `android.archs` 设成当前 matrix 的架构，spec 本身不用改。

**缓存**：`~/.buildozer` 与 `android/.buildozer` 按架构 + spec/prepare/recipes 的
hash 缓存；首次冷构建需下载 SDK/NDK 并交叉编译 Python（约 20–60 分钟），命中缓存后几分钟。

## Android 上的边界（已知限制）

APK 的 requirements 是**精简依赖集**（`python3,uvicorn,fastapi==0.115.0,
pydantic==1.10.19,starlette,httpx,pyyaml,python-multipart,websockets,
prompt_toolkit,setuptools`）；因 `pydantic-core` 的 Rust 扩展在 32 位 ARM 上
无法可靠获取/编译，Android 侧固定为 pydantic v1 纯 Python 组合，桌面依赖不受影响。
`p4a.extra_args` 另加 `--skip-prebuilt`，跳过 Android 平台 wheel 探测。
只列 Android 上能交叉编译或纯 Python 的包。因此：

- 移动端 WebView 形态不提供 pywebview 透明置顶 overlay 窗口；实时桌面模式在
  Android 上即使开启，也应按契约把 overlay 槽标为 `absent` 并留降级标记，
  网页端「正在进行」浮层仍可用。
- 桌面专属能力不进 APK：`pywebview` 内置窗口、`comtypes` / `computer_use` Windows UIA、
  实时桌面模式的真机采集与输入投递、以及每对话一个 agent **子进程**（Android 上
  `sys.executable` 不代表可执行的 Python）。这些槽在 Android 上应视为显式降级。
- `android/app/main.py` 优先加载完整 `app:app` 后端；若因平台缺少桌面专有依赖而导入失败，
  **回退到诊断页**（最小 ASGI 应用，显示 traceback），避免 WebView 白屏。
  日志可用 `adb logcat -s python:D` 查看。
- 产物是 **debug 签名** APK，可直接 `adb install -r`；上架需自行做 release 签名与 AAB。
- 首次构建失败时，CI 会把关键错误行与末尾日志写进 annotation，并上传
  `buildozer-log-<arch>` 完整日志，便于定位具体 recipe 或下载问题。
- `buildozer 1.6.0` 自带的旧 cmdline-tools 在 JDK 17 下装不了 build-tools
  （表现为 `Aidl not found`），CI 改用 runner 自带的新版 SDK 并补
  `tools/bin/sdkmanager` 软链；`android.sdk_path` 由 `APP_ANDROID_SDK_PATH` 覆盖。

## 远端连接（URL / cloudflared 隧道）

p4a 的 `webview` bootstrap 在 Java 侧固定 `loadUrl("http://127.0.0.1:6573/")`，只有 `--port`、
没有自定义 URL 的构建选项。因此**不改 Java 层**，在本地端口上放一个极小的 ASGI 连接页
（`android/connect.py`，由 `prepare.py` 复制为私有目录里的 `android_connect.py`）：

1. 每次启动都显示「连接」页：输入框可填任意 `http(s)` URL —— 局域网
   `http://192.168.x.x:6573`，或 cloudflared 之类隧道给出的
   `https://xxx.trycloudflare.com`（也可带 query 访问参数）。
2. 点「连接远端服务」→ 校验并保存到私有目录 `remote_url.txt` → WebView 导航到该地址。
   前端 WS 客户端按 `location.host` 构造 `ws:` / `wss:`，所以 https 隧道自动走 `wss`，
   **不需要为反代或隧道写任何兼容代码**（对应「4 本身不需要」）。
3. 点「使用本机服务」→ 跳 `/?local=1`，`ConnectApp` 把请求透传给 APK 自带的完整后端，
   与原来的本机形态一致。
4. 连接页常驻可回到：杀掉应用重启即显示；页上有「清除已保存地址」与错误提示。

`ConnectApp` 只接管 `/`、`/__connect/save`、`/__connect/clear`，其余路径与 `websocket` /
`lifespan` 全部透传后端；诊断页回退分支也补了 lifespan 应答，避免 uvicorn 启动卡住。
URL 校验只放行 http/https，拒绝 `javascript:` / `file:` / 内嵌账号密码 / 越界端口 /
空白与危险字符，以及指向本机 6573 的地址（应走「使用本机服务」）。

**远端服务侧**：若连的是本项目的桌面/服务器版，需让它的 `server.host` 可被访问
（局域网直连改 `0.0.0.0`，或让 cloudflared 指向其 `127.0.0.1:6573`）；登录仍走
服务端原有的密码认证，https 由隧道终结。本仓库不为反代子路径做额外适配。

**边界**：连接页与保存接口只在 `127.0.0.1` 本地端口，无认证，属设备本地信任边界；
URL 明文存私有目录，不建议在地址里放长期有效的凭据。跳到远端后，登录会话、配置、
工具与文件都以**远端服务**为准，APK 内的本地后端不再参与；远端的认证与 TLS 由
cloudflared / 反代侧负责。WebView 无法自定义请求头，若隧道启用了需要浏览器外额外
头或客户端证书的访问控制，需另行处理。Android 端不再单独支持子路径反代（前端静态
资源与 API 均为绝对路径）。

## 用法

```bash
# 在仓库页面 Actions → Android APK (ARM) → Run workflow
# 或本地 Linux / WSL2：
pip install buildozer==1.6.0 'cython<3.0'
python3 android/prepare.py --arch arm64-v8a
cd android && APP_ANDROID_ARCHS=arm64-v8a buildozer -v android debug
# 产物：android/bin/*.apk
```
