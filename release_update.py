#!/usr/bin/env python3
"""桌面端（无 .git 的安装包形态）Release 资产自更新。

git_update 负责源码仓库部署；本模块负责 Windows exe 安装器与 Linux DEB：
打包时写入 app_version.json 作为本地版本标识，检查阶段只读 GitHub Release API，
应用阶段下载对应平台/架构资产，交给独立 updater.py 进程安装并重启。
所有可变项（仓库、版本、平台、架构、资产名）来自清单或 Release 响应，不写死在核心逻辑。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
MANIFEST_NAME = "app_version.json"
CACHE_DIR = BASE_DIR / ".update_cache"
API_TIMEOUT = 10.0
DOWNLOAD_TIMEOUT = 120.0
MAX_ASSET_BYTES = 300 * 1024 * 1024
CACHE_TTL_OK = 60.0
CACHE_TTL_FAIL = 90.0

_lock = threading.Lock()
_cache: dict = {"ts": 0.0, "data": None, "ok": False}


def manifest(base_dir: Path | None = None) -> dict | None:
    """读取打包时写入的版本清单；源码部署没有这个文件。"""

    path = (base_dir or BASE_DIR) / MANIFEST_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("version", "platform", "arch", "repo"):
        if not str(data.get(key) or ""):
            return None
    return data


def _api_url(repo: str) -> str:
    safe_repo = urllib.parse.quote(str(repo).strip("/"), safe="/")
    return f"https://api.github.com/repos/{safe_repo}/releases/latest"


def fetch_release(repo: str, force: bool = False) -> tuple[dict | None, str]:
    """查最新 Release；成功后短缓存、失败后长缓存，避免每次访问页面都打 API。"""

    now = time.time()
    with _lock:
        ttl = CACHE_TTL_OK if _cache["ok"] else CACHE_TTL_FAIL
        if not force and _cache["data"] is not None and now - _cache["ts"] < ttl:
            return (_cache["data"] if _cache["ok"] else None, "")
    req = urllib.request.Request(_api_url(repo), headers={  # noqa: S310 - URL 由 HTTPS API 构造
        "Accept": "application/vnd.github+json",
        "User-Agent": "agents-desktop-updater",
    })
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT) as resp:  # noqa: S310 - 仅 HTTPS API 地址
            data = json.loads(resp.read().decode("utf-8", "replace"))
        if not isinstance(data, dict) or not data.get("tag_name"):
            raise ValueError("Release 响应缺少 tag_name")
        out = data
        err = ""
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        out, err = None, str(exc)
    with _lock:
        _cache.update({"ts": now, "data": out, "ok": out is not None})
    return out, err


def _version_key(text: str) -> tuple:
    parts = []
    for chunk in str(text).lstrip("v").split("+")[0].replace("-", ".").split("."):
        parts.append((0, int(chunk)) if chunk.isdigit() else (1, chunk))
    return tuple(parts)


def has_newer(local: str, tag: str) -> bool:
    """本地 dev 构建只要有正式 Release 就提示；正式版本按数字段比较。"""

    local, tag = str(local), str(tag).lstrip("v")
    if local == tag:
        return False
    if "+dev." in local:
        return True
    return _version_key(tag) > _version_key(local)


def asset_suffix(m: dict) -> str:
    """按清单声明的平台/架构给出资产名后缀；平台差异只在这里。"""

    platform, arch = str(m["platform"]), str(m["arch"])
    if platform == "windows":
        return f"windows-{arch}.exe"
    if platform == "linux":
        return f"_{arch}.deb"
    return ""


def select_asset(release: dict, m: dict) -> dict | None:
    suffix = asset_suffix(m)
    if not suffix:
        return None
    for item in release.get("assets") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if name.endswith(suffix) and str(item.get("browser_download_url") or "").startswith("https://"):
            return item
    return None


def info(force: bool = False, base_dir: Path | None = None, updating: bool = False) -> dict:
    """返回与 git_update.info() 同形的状态字典，额外带 update_kind / 资产字段。"""

    m = manifest(base_dir)
    result: dict[str, Any] = {
        "is_repo": False, "branch": "", "remote": "",
        "local_head": "", "remote_head": "", "behind": 0, "ahead": 0,
        "has_update": False, "dirty": False, "commits": [], "fetched": False,
        "error": "", "updating": updating, "update_kind": "git",
        "release_tag": "", "asset_name": "", "asset_url": "", "asset_size": 0,
        "release_url": "",
    }
    if m is None:
        result["error"] = "当前目录不是 Git 仓库，无法自动更新"
        return result

    result.update({"is_repo": True, "update_kind": "release",
                   "local_head": str(m["version"]), "remote": str(m["repo"])})
    release, err = fetch_release(str(m["repo"]), force=force)
    if release is None:
        result["error"] = "获取 Release 信息失败：" + (err or "未知错误")
        return result
    result["fetched"] = True
    tag = str(release.get("tag_name") or "")
    result["release_tag"] = tag
    result["remote_head"] = tag
    result["release_url"] = str(release.get("html_url") or "")
    asset = select_asset(release, m)
    if not has_newer(str(m["version"]), tag):
        return result
    if asset is None:
        result["error"] = "最新 Release 没有当前平台/架构的安装包"
        return result
    result.update({
        "has_update": True, "behind": 1,
        "asset_name": str(asset.get("name") or ""),
        "asset_url": str(asset.get("browser_download_url") or ""),
        "asset_size": int(asset.get("size") or 0) if str(asset.get("size") or "").isdigit() else 0,
        "commits": [{"hash": tag,
                     "subject": str(release.get("name") or tag),
                     "author": "", "when": str(release.get("published_at") or "")}],
    })
    return result


def download(asset_url: str, name: str, expected_size: int = 0,
             base_dir: Path | None = None) -> Path:
    """下载资产到运行时可写的缓存目录；限定 https、大小与超时。"""

    if not asset_url.startswith("https://"):
        raise ValueError("资产地址必须为 https")
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in str(name))
    if not safe or safe in (".", ".."):
        raise ValueError("资产名非法")
    cache = (base_dir or BASE_DIR) / CACHE_DIR.name
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / safe
    tmp = target.with_suffix(target.suffix + ".part")
    req = urllib.request.Request(asset_url, headers={"User-Agent": "agents-desktop-updater"})  # noqa: S310 - 已限定 https
    size = 0
    with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as resp:  # noqa: S310 - 上面已限定 https
        declared = int(resp.headers.get("Content-Length") or 0)
        if declared > MAX_ASSET_BYTES or (expected_size and declared > expected_size * 2):
            raise ValueError("资产体积异常")
        with open(tmp, "wb") as handle:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_ASSET_BYTES:
                    handle.close()
                    tmp.unlink(missing_ok=True)
                    raise ValueError("资产超过大小上限")
                handle.write(chunk)
    if declared and declared != size:
        tmp.unlink(missing_ok=True)
        raise ValueError("下载不完整")
    os.replace(tmp, target)
    return target


def prepare(base_dir: Path | None = None) -> dict:
    """检查并下载好资产，返回交给 updater.py 的描述。"""

    state = info(force=True, base_dir=base_dir)
    if not state.get("has_update"):
        raise ValueError(state.get("error") or "当前已是最新版本")
    path = download(state["asset_url"], state["asset_name"], state["asset_size"], base_dir)
    m = manifest(base_dir) or {}
    return {"path": str(path), "name": state["asset_name"], "tag": state["release_tag"],
            "platform": str(m.get("platform") or ""),
            "launcher": launcher(str(m.get("platform") or ""))}


def launcher(platform: str) -> str:
    """安装完成后的应用入口；Linux 走系统启动脚本以触发代码副本同步。"""

    if platform == "linux":
        return "/usr/bin/agents"
    return ""


def clear_cache(base_dir: Path | None = None) -> None:
    cache = (base_dir or BASE_DIR) / CACHE_DIR.name
    if cache.is_dir():
        for path in cache.glob("*"):
            try:
                path.unlink()
            except OSError:
                pass
