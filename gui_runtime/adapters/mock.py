"""空实现 / mock 实现：证明运行时在没有任何真实组件时也能装配、自检、降级。

所有组件名只出现在契约与本文件，核心运行时不认任何实现名。
"""

from __future__ import annotations

from . import Adapter


class _Null(Adapter):
    def produce(self, payload: dict) -> dict | None:
        return {"slot": self.slot, "mock": True, "input_keys": sorted(payload)}


class NullScreenStream(_Null):
    def observe(self, payload: dict) -> dict | None:
        return {"screen_frames": [], "frame_ref": None}


class NullAudioStream(_Null):
    def observe(self, payload: dict) -> dict | None:
        return {"audio_chunks": [], "voice_present": False}


class NullTokenizer(_Null):
    def produce(self, payload: dict) -> dict | None:
        return {"structured_tokens": {"frames": 0, "audio": 0, "ui": 0}}


class NullBackbone(_Null):
    def produce(self, payload: dict) -> dict | None:
        return {"action_blocks": [], "self_report": ""}


class NullGateAdapter(_Null):
    def produce(self, payload: dict) -> dict | None:
        return {"gate_decision": None}


class NullGrounding(_Null):
    def produce(self, payload: dict) -> dict | None:
        return {"grounding_evidence": None}


class NullExecutor(_Null):
    def produce(self, payload: dict) -> dict | None:
        return {"execution_report": {"ok": True, "mock": True}}


class NullTTS(_Null):
    def produce(self, payload: dict) -> dict | None:
        return {"speech_stream": []}


class NullOverlay(_Null):
    def produce(self, payload: dict) -> dict | None:
        return {"teaching_overlay": ""}


class NullSyncEvidence(_Null):
    def produce(self, payload: dict) -> dict | None:
        return {"precommit_evidence": None}


class NullPlanner(_Null):
    def produce(self, payload: dict) -> dict | None:
        return {"execution_graph": {"nodes": [], "branches": []}}


class NullReviewer(_Null):
    def produce(self, payload: dict) -> dict | None:
        return {"branch_evidence": None}


class NullAsyncAudit(_Null):
    def produce(self, payload: dict) -> dict | None:
        return {"trajectory_audit": {"complete": True}}
