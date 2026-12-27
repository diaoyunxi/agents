#!/usr/bin/env python3
"""Android APK 的「连接目标」入口：填 URL 直连远端服务（含 cloudflared 隧道）。

p4a webview bootstrap 的 Java 侧固定加载 http://127.0.0.1:6573/，没有自定义
URL 的构建选项；因此在本地端口上放一个极小的 ASGI 连接页：用户输入 URL 后
由 WebView 导航到该地址，前端 WS 客户端按 location.host 构造 wss/ws，天然适配
https 隧道。选「使用本机服务」则把请求透传给 APK 自带的完整后端。
"""

from __future__ import annotations

import html
import json
import os
import urllib.parse
from pathlib import Path
from typing import Any

URL_FILE = "remote_url.txt"
CONNECT_PATHS = {"/__connect/save", "/__connect/clear"}
LOCAL_FLAG = b"local=1"


def normalize_url(raw: str) -> str:
    """只放行 http/https 的绝对 URL；其余一律拒绝，避免 WebView 加载危险协议。"""

    url = str(raw or "").strip()
    if not url or len(url) > 2048 or any(c in url for c in ("\r", "\n", "\t", " ", "'", '"', "<", ">")):
        raise ValueError("URL 不能为空、过长或含空白与危险字符")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError("只支持 http:// 或 https:// 地址")
    if not parts.hostname:
        raise ValueError("URL 缺少主机名")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("URL 端口非法") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("URL 端口越界")
    if parts.username or parts.password:
        raise ValueError("URL 不应内嵌账号密码")
    # 去掉 fragment；保留 path / query（隧道常带访问参数），空 path 补根
    path = parts.path or "/"
    clean = urllib.parse.urlunsplit((parts.scheme.lower(), parts.netloc, path,
                                     parts.query, ""))
    if parts.hostname in ("127.0.0.1", "localhost") and port == 6573:
        raise ValueError("这是本机服务地址，请点「使用本机服务」")
    return clean


def load_url(base: Path | str) -> str:
    try:
        return normalize_url(Path(base, URL_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""


def save_url(base: Path | str, raw: str) -> str:
    url = normalize_url(raw)
    path = Path(base, URL_FILE)
    path.write_text(url, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return url


def clear_url(base: Path | str) -> None:
    Path(base, URL_FILE).unlink(missing_ok=True)


def page_html(saved: str) -> bytes:
    """内联连接页：无外部静态依赖，WebView 一启动即可用。"""

    value = html.escape(saved, quote=True)
    doc = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agents · 连接</title>
<style>
body{margin:0;padding:22px;background:#14161a;color:#e8eaf0;font-family:system-ui,sans-serif}
.card{max-width:520px;margin:6vh auto;background:#1e2128;border-radius:14px;padding:24px}
h2{margin:0 0 6px;font-size:22px}.hint{color:#9aa3b2;font-size:13px;line-height:1.6}
input{width:100%;box-sizing:border-box;padding:12px;margin:14px 0 10px;border-radius:8px;
 border:1px solid #3a4150;background:#12151a;color:#e8eaf0;font-size:15px}
button{width:100%;padding:12px;margin-top:8px;border:0;border-radius:8px;font-size:15px;cursor:pointer}
.primary{background:#4f7cff;color:#fff}.ghost{background:#2b3140;color:#dbe2f0}
.err{color:#ff8a8a;font-size:13px;min-height:18px}
code{background:#12151a;padding:2px 5px;border-radius:4px}
</style></head><body><div class="card">
<h2>Agents<span style="color:#4f7cff">.</span> 连接</h2>
<div class="hint">填入远端服务的完整 URL 后连接；支持局域网地址与
<code>https://*.trycloudflare.com</code> 这类隧道域名。登录账号与密码由远端服务提供。</div>
<input id="u" type="url" placeholder="https://example.trycloudflare.com" value="__VALUE__"
 autocomplete="url" autocapitalize="off" spellcheck="false">
<div class="err" id="e"></div>
<button class="primary" id="go">连接远端服务</button>
<button class="ghost" id="local">使用本机服务</button>
<button class="ghost" id="clear">清除已保存地址</button>
<div class="hint" style="margin-top:16px">每次启动都会显示本页，可随时改地址；
URL 明文存在应用私有目录，请勿在地址里携带长期有效的凭据。</div>
</div><script>
function post(path, body){return fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify(body||{})}).then(function(r){return r.json()});}
var u=document.getElementById('u'), e=document.getElementById('e');
document.getElementById('go').onclick=function(){
  e.textContent='';
  post('/__connect/save',{url:u.value}).then(function(r){
    if(r.ok){location.replace(r.url);}else{e.textContent=r.error||'连接失败';}
  }).catch(function(x){e.textContent=String(x);});
};
document.getElementById('local').onclick=function(){location.replace('/?local=1');};
document.getElementById('clear').onclick=function(){
  post('/__connect/clear',{}).then(function(){u.value='';e.textContent='已清除';});
};
</script></body></html>"""
    return doc.replace("__VALUE__", value).encode("utf-8")


class ConnectApp:
    """本地端口上的连接页 + 完整后端透传（ASGI 包装，不改后端代码）。"""

    def __init__(self, backend: Any, base: Path | str) -> None:
        self.backend = backend
        self.base = Path(base)

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            # lifespan / websocket 一律交回后端（WS 客户端按 location.host 连）
            await self.backend(scope, receive, send)
            return
        path = scope.get("path") or "/"
        query = scope.get("query_string") or b""
        if path == "/" and LOCAL_FLAG not in query:
            await self._page(send)
            return
        if path in CONNECT_PATHS and scope.get("method") == "POST":
            await self._command(path, receive, send)
            return
        await self.backend(scope, receive, send)

    @staticmethod
    async def _json(send: Any, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json; charset=utf-8"),
                                (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": body})

    async def _page(self, send: Any) -> None:
        body = page_html(load_url(self.base))
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/html; charset=utf-8"),
                                (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": body})

    async def _command(self, path: str, receive: Any, send: Any) -> None:
        raw = b""
        while True:
            msg = await receive()
            raw += msg.get("body", b"")
            if not msg.get("more_body"):
                break
        try:
            data = json.loads(raw.decode("utf-8", "replace") or "{}")
        except (ValueError, TypeError):
            data = {}
        if path == "/__connect/clear":
            clear_url(self.base)
            await self._json(send, {"ok": True})
            return
        try:
            url = save_url(self.base, str(data.get("url") or ""))
            await self._json(send, {"ok": True, "url": url})
        except ValueError as exc:
            await self._json(send, {"ok": False, "error": str(exc)}, 400)
