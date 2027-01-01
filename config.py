#!/usr/bin/env python3
"""全局配置中心：负责 config.json 的加载、保存、内存缓存与变更监听。

所有 AI 提供商、工具调用限制、MCP 服务器等配置都保存在 config.json，
程序启动时读取，运行期间若文件被外部修改（或通过 API 修改），会自动热加载。
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import threading
import time
import base64
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives import padding as _hazmat_padding
except ImportError:  # cryptography 未安装时退回简单加密（仍有盐值与随机 IV）
    PBKDF2HMAC = None
    _hazmat_padding = None

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
BACKUP_DIR = BASE_DIR / ".config_backups"

# 历史上被当作默认口令使用的弱值；检测到这些值时强制轮换，
# 避免「只判空」漏掉存量部署里残留的 root/root。
_KNOWN_WEAK_PASSWORDS = {
    "root", "admin", "password", "passw0rd", "123456", "changeme", "12345678",
    # config.json.example 早期版本留下的固定占位口令，保留它等于没有随机密码
    "<首次启动后请在设置页修改>",
}

DEFAULT_CONFIG: dict[str, Any] = {
    "server": {"host": "127.0.0.1", "port": 6573, "workspace": "."},
    "auth": {
        "enabled": True,
        "username": "admin",
        "password": "",  # 首次启动时自动生成随机密码，不再硬编码默认凭据
        "setup_done": False,
    },
    "sudo": {"enabled": False, "key": "", "iv": "", "ciphertext": ""},
    "ai": {
        "active_provider_id": "",
        "active_model": "",
        "max_tokens": 8192,
        "temperature": 0.7,
        "timeout": 180,
        "max_retries": 7,  # 429 退避的总尝试次数（含首次），耗尽后触发故障切换
        "use_function_calling": True,
    },
    "global_fallback_models": [],
    "providers": [],
    "tool_limits": {
        "enabled": True,
        "max_calls_per_round": 10,
        "max_total_calls": 60,
        "max_rounds": 25,
        "denied_tools": [],
        "allowed_tools": [],
        "require_confirmation": [],
    },
    "tool_toggles": {},  # 工具允许开关：{工具名: true/false}；缺省视为启用
    "custom": {},        # 自定义配置：任意键值，工具可通过 tools.get_custom_config() 读取
    "custom_prompts": [],  # 用户自定义 Prompt：{id, name, content, enabled}
    "vault": [],           # 密钥栏：{id, key, enabled, enc_key, iv, ciphertext}
    "mcp_servers": [],
    "web_search": {
        "provider": "duckduckgo",
        "api_key": "",
        "max_results": 8,
        "timeout": 20,
    },
    "compression": {
        # 纯代码上下文压缩：达到估算长度/占比时丢已消费 tool result、去重、剥固定模板
        "enabled": True,
        "context_window": 128000,  # 设定的上下文长度（估算 token）
        "trigger_ratio": 0.8,      # 占 context_window 的比例阈值
        "trigger_chars": 0,        # 绝对字符阈值；0=只用占比
        "keep_recent_tool_rounds": 2,
        "max_output_chars": 2000,
        "dedupe": True,
        "min_gain_ratio": 0.05,
    },
    "worker": {
        "idle_ttl": 600,          # 空闲多少秒后回收子进程（下条消息再拉起）
        "max_restarts": 5,        # 连续崩溃重拉上限，超过则停止自动重拉
        "restart_backoff": 1.0,   # 崩溃重拉指数退避基数（秒）：1/2/4/8/16...
        "restart_cap": 60.0,      # 单次退避上限（秒）
    },
    "gui_runtime": {
        # 对话页「实时桌面」模式的功能开关；默认关闭
        "enabled": False,
        # real=真机适配器；mock=空实现（装配自检/降级演练）
        "profile": "real",
        # 每个可注入槽的 OpenAI 兼容服务地址（槽名由 spec/slots.yaml 声明）。
        # 形如 {"backbone": {"base_url": "http://127.0.0.1:8080", "model": "local-model"}}；
        # 留空则该槽保持默认适配器并显式降级留标记。
        "services": {},
    },
    "ui": {
        "theme": "dark",
        # embedded=内置轻量 WebView 窗口；system=显式回退系统浏览器；none=不弹窗
        "browser": "embedded",
        "window": {"width": 1280, "height": 820, "title": "Agents"},
    },
}

_lock = threading.RLock()
_cache: dict[str, Any] = {}
_cache_mtime: float = 0.0
_listeners: list[Callable[[dict[str, Any]], None]] = []

# 对话级工作区覆盖：为空表示使用 config.json 中的默认工作区
_workspace_override: ContextVar[Path | None] = ContextVar("workspace_override", default=None)


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in (override or {}).items():
        if key in out and isinstance(out[key], dict) and isinstance(value, dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _notify(config: dict[str, Any]) -> None:
    for cb in list(_listeners):
        try:
            cb(config)
        except Exception as exc:  # noqa: BLE001
            print(f"[config] listener error: {exc}")


def on_change(callback: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
    """注册配置变更回调，返回取消注册的函数。"""

    def _remove() -> None:
        with _lock:
            if callback in _listeners:
                _listeners.remove(callback)

    with _lock:
        _listeners.append(callback)
    return _remove


def _backup() -> None:
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dest = BACKUP_DIR / f"config-{stamp}.json"
        shutil.copy2(CONFIG_PATH, dest)
        # copy2 会保留源文件权限；备份里同样含密钥，必须强制收紧
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass
        backups = sorted(BACKUP_DIR.glob("config-*.json"))
        for old in backups[:-20]:
            old.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass


def _write_secret_file(path: Path, text: str) -> None:
    """以 0600 写入含密钥的文件再原子替换，避免 umask 造成的可读窗口。"""

    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fd = -1
    finally:
        if fd != -1:
            os.close(fd)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def ensure_credentials() -> dict[str, Any]:
    """确保持久化配置中存在有效的认证凭据。

    若 config.json 不存在或 auth.password 为空，则自动生成随机密码并落盘，
    避免使用硬编码默认凭据带来的安全风险。
    """

    cfg = load()
    auth = cfg.get("auth", {})
    stored = str(auth.get("password") or "")
    # 存量部署的 config.json 里 password 仍是历史默认弱口令（例如 "root"），
    # 此时「非空」并不代表安全，只判空会跳过轮换。故一并识别已知弱口令。
    if not stored or stored.lower() in _KNOWN_WEAK_PASSWORDS:
        generated = secrets.token_urlsafe(16)
        cfg = update(lambda c: c.setdefault("auth", {}).update({"password": generated}) or None)
    return cfg


def load(force: bool = False) -> dict[str, Any]:
    """读取配置；默认带 mtime 缓存检测，实现外部修改热加载。"""

    global _cache, _cache_mtime
    with _lock:
        if not CONFIG_PATH.exists():
            save(DEFAULT_CONFIG)
            return _cache
        try:
            mtime = CONFIG_PATH.stat().st_mtime
        except OSError:
            return _cache
        if not force and _cache and abs(mtime - _cache_mtime) < 1e-6:
            return _cache
        # 存量部署的 config.json 可能是 0644，加载时就要收紧，不能等下一次 save
        try:
            if CONFIG_PATH.stat().st_mode & 0o077:
                os.chmod(CONFIG_PATH, 0o600)
        except OSError:
            pass
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            print(f"[config] 解析失败，沿用上次配置: {exc}")
            return _cache
        config = _deep_merge(DEFAULT_CONFIG, raw)
        changed = json.dumps(config, sort_keys=True) != json.dumps(_cache, sort_keys=True)
        _cache = config
        _cache_mtime = mtime
        if changed and _listeners:
            _notify(config)
        return _cache


def save(config: dict[str, Any]) -> dict[str, Any]:
    global _cache, _cache_mtime
    with _lock:
        merged = _deep_merge(DEFAULT_CONFIG, config or {})
        if CONFIG_PATH.exists():
            _backup()
        _write_secret_file(CONFIG_PATH, json.dumps(merged, indent=2, ensure_ascii=False))
        _cache = merged
        _cache_mtime = CONFIG_PATH.stat().st_mtime
        _notify(merged)
        return _cache


def update(mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """以函数式方式局部更新配置并落盘。"""

    with _lock:
        current = load(force=True)
        draft = json.loads(json.dumps(current))
        mutator(draft)
        return save(draft)


def get(path: str, default: Any = None) -> Any:
    """按 "a.b.c" 路径读取配置值。"""

    node: Any = load()
    for part in path.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return default
    return node


def set_value(path: str, value: Any) -> dict[str, Any]:
    parts = path.split(".")

    def _mutate(cfg: dict[str, Any]) -> None:
        node = cfg
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value

    return update(_mutate)


# --------------------------------------------------------------------------- #
# 槽位服务地址（gui_runtime.services）：地址是运行时配置，槽名来自契约
# --------------------------------------------------------------------------- #


def normalize_gui_services(submitted: Any, allowed_slots: set[str]) -> dict:
    """校验并规范化服务地址映射；api_key 留空表示不修改（设置页不回显）。"""

    if not isinstance(submitted, dict):
        raise ValueError("gui_runtime.services 必须是对象")
    stored = get("gui_runtime.services", {}) or {}
    stored = stored if isinstance(stored, dict) else {}
    # 以已存配置为底做合并：单独提交一个槽也不会把其它槽的地址/密钥清掉
    cleaned: dict[str, dict] = {k: dict(v) for k, v in stored.items() if isinstance(v, dict)}
    for slot, value in submitted.items():
        if slot not in allowed_slots:
            raise ValueError(f"未注册的服务槽位: {slot}")
        if isinstance(value, str):
            value = {"base_url": value}
        if not isinstance(value, dict):
            raise ValueError(f"服务配置必须是对象或地址字符串: {slot}")
        old = stored.get(slot)
        old = old if isinstance(old, dict) else {}
        item = {"base_url": str(value.get("base_url") or "").strip().rstrip("/"),
                "model": str(value.get("model") or "").strip()}
        # 设置页不回显 api_key，留空时从最新存储值补回；clear_api_key 用于显式清除
        if str(value.get("clear_api_key") or "") in ("1", "true", "True"):
            item["api_key"] = ""
        else:
            item["api_key"] = str(value.get("api_key") or "") or str(old.get("api_key") or "")
        if value.get("timeout") not in (None, ""):
            try:
                item["timeout"] = max(1.0, min(float(value["timeout"]), 120.0))
            except (TypeError, ValueError):
                raise ValueError(f"超时必须是数值: {slot}")
        elif old.get("timeout") not in (None, ""):
            item["timeout"] = old["timeout"]
        base = item["base_url"]
        if base and not (base.startswith("http://") or base.startswith("https://")):
            raise ValueError(f"服务地址必须以 http:// 或 https:// 开头: {slot}")
        cleaned[slot] = item
    return cleaned


# --------------------------------------------------------------------------- #
# 数组类配置（providers / mcp_servers）的提交校验与合并
# --------------------------------------------------------------------------- #

_MASKED_HEADER = "***"


def list_item_id(key: str, item: dict) -> str:
    """与 mcp_manager._server_id / provider 的 id 语义保持一致。"""

    if key == "mcp_servers":
        return str(item.get("id") or "{0}::{1}".format(item.get("name", "mcp"), item.get("command", "")))
    return str(item.get("id") or item.get("name") or "")


def validate_list_update(key: str, value: Any) -> str:
    """校验数组类配置提交；返回错误说明，空串表示通过。"""

    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        return f"{key} 必须是对象数组"
    if key != "mcp_servers":
        return ""
    seen: set[str] = set()
    for item in value:
        # public_config() 会对 headers 调 .keys()：非映射值会让后续配置读取全部失败
        if not isinstance(item.get("headers", {}), dict):
            return "mcp_servers[].headers 必须是对象"
        if not isinstance(item.get("env", {}), dict):
            return "mcp_servers[].env 必须是对象"
        sid = list_item_id(key, item)
        if sid in seen:
            return f"MCP 服务器标识重复: {sid}"
        seen.add(sid)
    return ""


def _restore_list_secrets(key: str, submitted: dict, stored: dict) -> dict:
    """public_config() 会删除 env、把 headers 值替换为 ***、清空 provider api_key。

    客户端把该视图整体回写时，用最新存储值补回这些字段，避免保存一次设置
    就把所有已配置的凭据清掉。
    """

    item = dict(submitted)
    if key == "mcp_servers":
        if "env" not in item and isinstance(stored.get("env"), dict):
            item["env"] = dict(stored["env"])
        headers, stored_headers = item.get("headers"), stored.get("headers")
        if isinstance(headers, dict) and isinstance(stored_headers, dict):
            item["headers"] = {
                k: (stored_headers[k] if v == _MASKED_HEADER and k in stored_headers else v)
                for k, v in headers.items()
            }
    elif key == "providers":
        if not item.get("api_key") and item.get("has_api_key") and stored.get("api_key"):
            item["api_key"] = stored["api_key"]
        headers, stored_headers = item.get("headers"), stored.get("headers")
        if isinstance(headers, dict) and isinstance(stored_headers, dict):
            item["headers"] = {
                k: (stored_headers[k] if v == _MASKED_HEADER and k in stored_headers else v)
                for k, v in headers.items()
            }
        item.pop("has_api_key", None)
        item.pop("has_headers", None)
    return item


def apply_list_update(cfg: dict, key: str, submitted: list) -> None:
    """把提交的数组变更应用到 cfg 中的最新存储数组。

    以提交项为权威集合（保证删除/停用生效），但按有效 ID 与最新存储项对齐，
    补回被脱敏或未提交的字段，避免旧快照覆盖掉并发写入的最新凭据。
    """

    latest = cfg.get(key) or []
    stored: dict[str, dict] = {}
    for item in latest:
        if isinstance(item, dict):
            stored[list_item_id(key, item)] = item
    cfg[key] = [
        _restore_list_secrets(key, item, stored.get(list_item_id(key, item), {}))
        for item in submitted
    ]


class WorkspaceError(Exception):
    """工作区不存在或路径不合法。"""


def resolve_workspace(path: str | Path | None = None) -> Path:
    """把工作区路径解析为绝对路径。

    - 空值 / "."  → 程序目录（BASE_DIR）
    - "~" / "~/xxx" → 展开用户主目录
    - 绝对路径 → 直接 resolve
    - 其它相对路径 → 抛 WorkspaceError（不允许）
    """

    raw = str(path).strip() if path is not None else ""
    if not raw or raw == ".":
        return BASE_DIR
    expanded = Path(raw).expanduser()
    if not expanded.is_absolute():
        raise WorkspaceError(
            f"工作区路径必须为绝对路径或以 ~ 开头，收到相对路径: {raw!r}"
        )
    return expanded.resolve()


def workspace_dir() -> Path:
    """返回当前生效的工作区；不存在时抛出 WorkspaceError。

    对话进行中可能被 use_workspace 临时覆盖。
    """

    override = _workspace_override.get()
    ws = override if override is not None else resolve_workspace(get("server.workspace", "."))
    if not ws.is_dir():
        raise WorkspaceError(f"工作区目录不存在: {ws}")
    return ws


@contextmanager
def use_workspace(path: str | Path | None = None) -> Iterator[Path]:
    """在上下文内把工作区切换为 path（空值表示沿用默认工作区）。

    仅影响当前请求的任务上下文，多个对话互不干扰。
    目录不存在时抛出 WorkspaceError。
    """

    raw = "" if path is None else str(path).strip()
    if not raw:
        yield workspace_dir()
        return
    resolved = resolve_workspace(raw)
    if not resolved.is_dir():
        raise WorkspaceError(f"工作区目录不存在: {resolved}")
    token = _workspace_override.set(resolved)
    try:
        yield resolved
    finally:
        _workspace_override.reset(token)


def tools_dir() -> Path:
    return BASE_DIR / "tools"


def skills_dir() -> Path:
    return BASE_DIR / "skills"


def start_watcher(interval: float = 2.0) -> threading.Thread:
    """后台轮询 config.json 的 mtime，实现外部修改热加载。"""

    def _loop() -> None:
        while True:
            time.sleep(interval)
            try:
                load()
            except Exception:  # noqa: BLE001
                pass

    thread = threading.Thread(target=_loop, name="config-watcher", daemon=True)
    thread.start()
    return thread


def _fallback_xor(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    """cryptography 不可用时的简单可逆加密（仅依赖 Python 标准库）。"""
    if not key or not iv:
        raise ValueError("key/iv 不能为空")
    out = bytearray(len(plaintext))
    for i, byte in enumerate(plaintext):
        out[i] = byte ^ key[i % len(key)] ^ iv[i % len(iv)]
    return bytes(out)


def encrypt_sudo_password(password: str) -> dict[str, str]:
    """加密 sudo 密码并返回可存入 config.json 的 base64 字段。

    使用随机 key/iv，优先 AES-CBC + PBKDF2；cryptography 未安装时退回 XOR，
    保证服务在最小依赖下也能保存/校验 sudo 密码。
    """
    if not password:
        raise ValueError("sudo 密码不能为空")
    key = secrets.token_bytes(32)
    iv = secrets.token_bytes(16)
    if PBKDF2HMAC is not None and _hazmat_padding is not None:
        kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=iv, iterations=200_000)
        aes_key = kdf.derive(password.encode("utf-8"))
        padder = _hazmat_padding.PKCS7(128).padder()
        padded = padder.update(password.encode("utf-8")) + padder.finalize()
        cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv))
        encryptor = cipher.encryptor()
        ciphertext = encryptor.update(padded) + encryptor.finalize()
    else:
        ciphertext = _fallback_xor(key, iv, password.encode("utf-8"))
    return {
        "key": base64.b64encode(key).decode("ascii"),
        "iv": base64.b64encode(iv).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
    }


def verify_sudo_password(password: str, sudo_cfg: dict[str, Any] | None) -> bool:
    """校验密码是否匹配 config 中保存的 sudo 加密块。"""
    if not password or not sudo_cfg or not sudo_cfg.get("ciphertext"):
        return False
    try:
        key = base64.b64decode(str(sudo_cfg.get("key") or ""))
        iv = base64.b64decode(str(sudo_cfg.get("iv") or ""))
        ciphertext = base64.b64decode(str(sudo_cfg.get("ciphertext") or ""))
    except Exception:  # noqa: BLE001
        return False
    try:
        if PBKDF2HMAC is not None and _hazmat_padding is not None:
            kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=iv, iterations=200_000)
            aes_key = kdf.derive(password.encode("utf-8"))
            cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv))
            decryptor = cipher.decryptor()
            padded = decryptor.update(ciphertext) + decryptor.finalize()
            unpadder = _hazmat_padding.PKCS7(128).unpadder()
            return unpadder.update(padded) + unpadder.finalize() == password.encode("utf-8")
        return _fallback_xor(key, iv, ciphertext) == password.encode("utf-8")
    except Exception:  # noqa: BLE001
        return False


def encrypt_secret(value: str) -> dict[str, str]:
    """把任意字符串加密成可存入 config.json 的密文块（密钥栏用）。

    与 sudo 密码同一套机制：随机 key/iv + AES-CBC（或最小依赖下的 XOR），
    作用是防肉眼直读 config.json；key 与 iv 仍随配置保存，不是硬件级保密。
    """
    raw = str(value or "").encode("utf-8")
    key = secrets.token_bytes(32)
    iv = secrets.token_bytes(16)
    if _hazmat_padding is not None:
        padder = _hazmat_padding.PKCS7(128).padder()
        padded = padder.update(raw) + padder.finalize()
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
        encryptor = cipher.encryptor()
        ciphertext = encryptor.update(padded) + encryptor.finalize()
    else:
        ciphertext = _fallback_xor(key, iv, raw)
    return {
        "enc_key": base64.b64encode(key).decode("ascii"),
        "iv": base64.b64encode(iv).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
    }


def decrypt_secret(block: dict | None) -> str:
    """解密密钥栏密文块；损坏或字段缺失时返回空串。"""
    if not isinstance(block, dict) or not block.get("ciphertext"):
        return ""
    try:
        key = base64.b64decode(str(block.get("enc_key") or ""))
        iv = base64.b64decode(str(block.get("iv") or ""))
        ciphertext = base64.b64decode(str(block.get("ciphertext") or ""))
        if _hazmat_padding is not None:
            cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
            decryptor = cipher.decryptor()
            padded = decryptor.update(ciphertext) + decryptor.finalize()
            unpadder = _hazmat_padding.PKCS7(128).unpadder()
            raw = unpadder.update(padded) + unpadder.finalize()
        else:
            raw = _fallback_xor(key, iv, ciphertext)
        return raw.decode("utf-8", errors="strict")
    except Exception:
        return ""


def public_config(include_secrets: bool = False) -> dict[str, Any]:
    """给前端使用的配置视图，可选择隐藏 api_key。"""

    config = json.loads(json.dumps(load()))
    if not include_secrets:
        for provider in config.get("providers", []):
            if provider.get("api_key"):
                provider["api_key"] = ""
                provider["has_api_key"] = True
            # 自定义 headers 也可能携带 Authorization 等凭据，同样只给「已配置」提示
            headers = provider.get("headers")
            if isinstance(headers, dict) and headers:
                provider["headers"] = {k: _MASKED_HEADER for k in headers}
                provider["has_headers"] = True
    for server in config.get("mcp_servers", []):
        server.pop("env", None)
        for item in server.get("headers", {}).keys():
            server["headers"][item] = "***"
    ws = config.get("web_search", {})
    if ws.get("api_key"):
        ws["api_key"] = ""
        ws["has_api_key"] = True
    auth = config.setdefault("auth", {})
    auth.pop("password", None)
    auth["has_password"] = bool(load().get("auth", {}).get("password"))
    sudo = config.setdefault("sudo", {})
    sudo["has_password"] = bool(sudo.get("ciphertext"))
    for key in ("key", "iv", "ciphertext"):
        sudo.pop(key, None)
    services = (config.setdefault("gui_runtime", {}).get("services") or {})
    if isinstance(services, dict):
        for item in services.values():
            if isinstance(item, dict) and item.get("api_key"):
                item["api_key"] = ""
                item["has_api_key"] = True
    for item in config.get("vault", []) or []:
        if not isinstance(item, dict):
            continue
        item["has_value"] = bool(item.get("ciphertext"))
        for key in ("enc_key", "iv", "ciphertext"):
            item.pop(key, None)
    return config
