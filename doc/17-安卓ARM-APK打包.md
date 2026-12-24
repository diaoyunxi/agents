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
| `android/prepare.py` | 构建前组装 `android/app/` 私有目录：复制仓库源码与 `web/` 静态资源，写入 Android 专用 `main.py` 与默认 `config.json` |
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

## 用法

```bash
# 在仓库页面 Actions → Android APK (ARM) → Run workflow
# 或本地 Linux / WSL2：
pip install buildozer==1.6.0 'cython<3.0'
python3 android/prepare.py --arch arm64-v8a
cd android && APP_ANDROID_ARCHS=arm64-v8a buildozer -v android debug
# 产物：android/bin/*.apk
```
