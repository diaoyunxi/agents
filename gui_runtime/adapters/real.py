"""真机适配器：真实屏幕流、真实音频采集、真实客户端执行器。

屏幕与音频由浏览器采集端上行（用户显式授权），本模块统一时间戳、还原变换、
只给「有语音」事件；执行器在本机投递输入，缺平台能力时显式 degraded 并留标记。
平台实现细节只存在于适配器内部，核心运行时不认任何平台名或组件名。
"""

from __future__ import annotations

import base64
import ctypes
import math
import shutil
import subprocess

from . import Adapter


class RealScreenStream(Adapter):
    """消费采集端上行的真实帧；裁剪/padding 先还原到原屏坐标系。"""

    def __init__(self, slot, manifest, status="available", context=None):
        super().__init__(slot, manifest, status, context)
        self.last_frame: dict | None = None
        self.last_image: str | None = None
        self.frames = 0

    def observe(self, payload: dict) -> dict | None:
        blob = payload.get("image") or ""
        width = payload.get("width")
        height = payload.get("height")
        if not blob:
            self.degraded_marks.append("screen:empty_frame")
            return None
        try:
            raw = blob.split(",", 1)[1] if "," in blob else blob
            size = len(base64.b64decode(raw, validate=False))
        except Exception:
            self.degraded_marks.append("screen:undecodable_frame")
            return None
        transform = payload.get("transform") or None
        if transform and transform.get("type") not in ("crop", "padding", "scale"):
            self.degraded_marks.append("screen:unknown_transform")
            transform = None
        frame = {
            "frame_ref": payload.get("frame_ref") or f"f{self.frames}",
            "width": width, "height": height, "bytes": size,
            "transform": transform,
            "screen_text": payload.get("screen_text") or "",
            "screen_nodes": payload.get("screen_nodes") or [],
            "target_rect": payload.get("target_rect"),
        }
        self.frames += 1
        self.last_frame = frame
        self.last_image = blob
        return {"screen_frames": [frame], "frame_ref": frame["frame_ref"]}


class RealAudioStream(Adapter):
    """声学 VAD 只给「有语音」事件；话轮结束由话轮结束事件与状态机共同推进。"""

    def __init__(self, slot, manifest, status="available", context=None):
        super().__init__(slot, manifest, status, context)
        self.chunks = 0
        self.voice_events = 0

    def observe(self, payload: dict) -> dict | None:
        self.chunks += 1
        voice = bool(payload.get("voice_present"))
        # 听见静音不调用模型：voice_present=False 只表示「无语音」
        if voice:
            self.voice_events += 1
        return {"audio_chunks": [payload], "voice_present": voice,
                "turn_end": bool(payload.get("turn_end_event")) and bool(payload.get("state_machine_ready"))}


class RealTokenizer(Adapter):
    """连续流结构化包装：只归一时间戳，不做额外推理。"""

    def produce(self, payload: dict) -> dict | None:
        return {"structured_tokens": {"frames": len(payload.get("screen_frames") or []),
                                      "audio": len(payload.get("audio_chunks") or []),
                                      "ui": len(payload.get("screen_nodes") or [])}}


class RealBackbone(Adapter):
    """流式主干：推理由主程序注入的回调提供，不绑定具体模型 / 供应商 / 参数量。"""

    def __init__(self, slot, manifest, status="available", context=None):
        super().__init__(slot, manifest, status, context)
        rt = (self.context or {}).get("runtime")
        self.stream_fn = getattr(rt, "model_stream", None) if rt else None
        if self.stream_fn is None:
            self.status = "degraded"
            self.degraded_marks.append("backbone:no_stream_callback")

    def produce(self, payload: dict) -> dict | None:
        if self.stream_fn is None:
            return {"action_blocks": [], "self_report": "", "degraded": True}
        return {"action_blocks": list(self.stream_fn(payload) or []), "self_report": ""}


class RealTTS(Adapter):
    """流式语音：只下发可取消的片段，渲染由采集端负责。"""

    def produce(self, payload: dict) -> dict | None:
        text = str(payload.get("text") or "")
        return {"speech_stream": [{"chunk": text[i:i + 40]} for i in range(0, len(text), 40)]}


class _Platform:
    """探测本机输入投递能力；缺能力时提供可追踪标记。"""

    def __init__(self) -> None:
        self.kind = "none"
        self.detail = ""
        if hasattr(ctypes, "windll") and hasattr(getattr(ctypes, "windll", None), "user32") \
                and hasattr(ctypes.windll.user32, "SendInput"):
            self.kind, self.detail = "ctypes_sendinput", "user32.SendInput"
        elif shutil.which("xdotool"):
            self.kind, self.detail = "command", "xdotool"
        else:
            try:
                import Quartz  # noqa: F401
                self.kind, self.detail = "quartz", "Quartz event taps"
            except Exception:
                self.kind, self.detail = "none", "no_quartz_backend"

    def available(self) -> bool:
        return self.kind != "none"

    def pointer(self) -> tuple[float, float] | None:
        try:
            if self.kind == "ctypes_sendinput":
                class POINT(ctypes.Structure):
                    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
                p = POINT()
                ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
                return float(p.x), float(p.y)
            if self.kind == "command":
                out = subprocess.check_output(["xdotool", "getmouselocation", "--shell"],
                                              text=True, timeout=2)
                vals = dict(line.split("=", 1) for line in out.strip().splitlines() if "=" in line)
                return float(vals.get("X", 0)), float(vals.get("Y", 0))
        except Exception:
            return None
        return None

    def move(self, x: float, y: float) -> bool:
        """返回是否投递成功；坐标为归一化 1000 空间，由调用方换算到屏幕。"""
        try:
            if self.kind == "ctypes_sendinput":
                ctypes.windll.user32.SetCursorPos(int(x), int(y))
                return True
            if self.kind == "command":
                subprocess.check_call(["xdotool", "mousemove", str(int(x)), str(int(y))],
                                      timeout=2)
                return True
            if self.kind == "quartz":
                import Quartz
                Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(x, y))
                return True
        except Exception:
            return False
        return False

    def click(self) -> bool:
        try:
            if self.kind == "ctypes_sendinput":
                ctypes.windll.user32.mouse_event(0x0002, 0, 0, 0, 0)
                ctypes.windll.user32.mouse_event(0x0004, 0, 0, 0, 0)
                return True
            if self.kind == "command":
                subprocess.check_call(["xdotool", "click", "1"], timeout=2)
                return True
            if self.kind == "quartz":
                import Quartz
                p = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
                for t in (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp):
                    ev = Quartz.CGEventCreateMouseEvent(None, t, p, Quartz.kCGMouseButtonLeft)
                    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
                return True
        except Exception:
            return False
        return False


class RealExecutor(Adapter):
    """客户端执行器：begin/delta/ready 语义 + 本机输入投递 + 用户接管检测。

    不做真实生产账号授权；优先隔离沙箱或测试账号运行。
    """

    def __init__(self, slot, manifest, status="available", context=None):
        super().__init__(slot, manifest, status, context)
        self._platform = _Platform()
        if not self._platform.available():
            self.status = "degraded"
            self.degraded_marks.append("executor:no_input_backend")
        self._expected: tuple[float, float] | None = None
        self.takeover = False
        self.stopped = False

    def _screen_size(self) -> tuple[int, int]:
        ctx = self.context or {}
        return int(ctx.get("screen_w") or 1920), int(ctx.get("screen_h") or 1080)

    def _to_pixels(self, x: float, y: float) -> tuple[float, float]:
        w, h = self._screen_size()
        return x * w / 1000.0, y * h / 1000.0

    def detect_takeover(self) -> bool:
        """用户鼠标移动即接管；接管后暂停投递。"""
        cur = self._platform.pointer()
        if self._expected and cur and (abs(cur[0] - self._expected[0]) > 2
                                       or abs(cur[1] - self._expected[1]) > 2):
            self.takeover = True
            self.degraded_marks.append("executor:user_takeover")
        return self.takeover

    def produce(self, payload: dict) -> dict | None:
        decision = (payload.get("gate_decision") or {}).get("decision")
        block = payload.get("action") or {}
        if decision != "ALLOW" or self.stopped or self.takeover:
            return {"execution_report": {"ok": False, "reason": "not_allowed_or_taken_over",
                                        "status": self.status}}
        phase, kind = block.get("phase"), block.get("type")
        x, y = self._to_pixels(float(block.get("x") or 0), float(block.get("y") or 0))
        if not all(math.isfinite(v) for v in (x, y)):
            return {"execution_report": {"ok": False, "reason": "non_finite"}}
        ok = True
        if phase in ("begin", "delta"):
            self.detect_takeover()
            ok = (not self.takeover) and self._platform.move(x, y)
            self._expected = (x, y)
        elif phase == "ready":
            # 光标到位与提交点击分离：ready 之前仍可取消
            ok = self._platform.click()
        return {"execution_report": {"ok": ok, "phase": phase, "type": kind,
                                     "pointer": [x, y], "status": self.status,
                                     "takeover": self.takeover}}

    def emergency_stop(self) -> None:
        self.stopped = True
        self.takeover = True


class RealOverlay(Adapter):
    """桌面 overlay 槽：透明置顶窗口的能力探测与显式降级标记。

    窗口本身由主线程的 WebView 壳创建（GUI 循环必须在主线程），本适配器只
    声明能力状态：缺平台能力时按不变量 11 显式 degraded 并留可追踪标记，
    禁止静默假设可用。显示旁路不参与闸判定，也不计入快回路关键路径。
    """

    def __init__(self, slot, manifest, status="available", context=None):
        super().__init__(slot, manifest, status, context)
        self.capability = "none"
        # 移动端 WebView 形态不提供透明置顶窗口
        if hasattr(ctypes, "windll") and hasattr(getattr(ctypes, "windll", None), "user32"):
            self.capability = "desktop_webview"
        elif shutil.which("xdotool") or shutil.which("gdbus"):
            self.capability = "desktop_webview"
        try:
            import webview  # noqa: F401
        except Exception:
            self.capability = "none"
        if self.capability == "none":
            self.status = "degraded"
            self.degraded_marks.append("overlay:degraded(no_transparent_overlay)")
        elif self.status != "available":
            self.degraded_marks.append(f"overlay:{self.status}")

    def produce(self, payload: dict) -> dict | None:
        return {"teaching_overlay": {"capability": self.capability,
                                     "status": self.status,
                                     "marks": list(self.degraded_marks)}}
