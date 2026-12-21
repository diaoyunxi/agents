[app]
title = Agents
package.name = agents
package.domain = org.agents

# p4a webview bootstrap 的私有目录：由 android/prepare.py 在构建前组装，
# 内含 main.py 入口、完整项目源码与默认 config.json（见 .gitignore）。
source.dir = app
source.include_exts = py,pyi,html,js,css,json,yaml,md,png,jpg,svg,txt,ico,woff2
source.exclude_dirs = .git,.github,__pycache__,tests,.buildozer,bin,dist,worker_logs,.worker_state,.gui_runtime,chat,spec/fixtures

version = 0.1

# 只声明 Android 上能交叉编译/纯 Python 的依赖；桌面专属依赖不进 APK。
# pydantic-core 是 Rust 扩展，在 32 位 ARM 上无法可靠获取/编译，
# 因此固定为 FastAPI + pydantic v1 纯 Python 组合（Android 侧专有，不改桌面依赖）。
requirements = python3,uvicorn,fastapi==0.115.0,pydantic==1.10.19,starlette,httpx,pyyaml,python-multipart,websockets,prompt_toolkit,setuptools

orientation = portrait
fullscreen = 0

android.permissions = INTERNET,ACCESS_NETWORK_STATE,WAKE_LOCK
android.api = 35
android.minapi = 21
android.ndk_api = 21
android.archs = arm64-v8a
android.accept_sdk_license = True
# CI 用 APP_ANDROID_SDK_PATH 指向 runner 自带的新版 cmdline-tools SDK；
# buildozer 默认下载的老版 cmdline-tools (6514223) 在 JDK 17 下装不了 build-tools。
android.sdk_path =
# 所需 SDK 组件由 CI 预先装好，跳过 buildozer 自己的 sdkmanager 更新。
android.skip_update = True
android.allow_backup = True
android.release_artifact = apk
android.debug_artifact = apk

# WebView + Python Web 服务器形态：不引入 SDL2 / Kivy 原生图形栈。
p4a.bootstrap = webview
# WebView 加载的本地服务端口，必须与 main.py 里 uvicorn 的端口一致。
# --skip-prebuilt：不探测 Android 平台 wheel，避免 32 位 ARM 上 prebuilt 误判
p4a.extra_args = --port=6573 --skip-prebuilt

[buildozer]
log_level = 2
warn_on_root = 1
bin_dir = bin
