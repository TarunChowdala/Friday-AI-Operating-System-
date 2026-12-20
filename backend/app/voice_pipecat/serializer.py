"""JSON WebSocket serializer matching frontend useFridayWebSocket.ts exactly."""
from __future__ import annotations

import base64
import json
import time
from typing import Any

from pipecat.frames.frames import (
    ErrorFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    OutputAudioRawFrame,
    TextFrame,
    TranscriptionFrame,
    TTSTextFrame,
)
from pipecat.serializers.base_serializer import FrameSerializer

from app.core.logger import get_logger

logger = get_logger(__name__)


def _now_ms() -> int:
    return int(time.time() * 1000)


class JarvisFrameSerializer(FrameSerializer):
    """Translates between JARVIS's existing browser JSON protocol and Pipecat frames.

    Inbound (browser → backend):
      - {"type": "audio", "data": "<b64>", "format": "pcm_s16le", "sample_rate": 16000}
      - {"type": "text", "data": "..."}
      - {"type": "interrupt"}

    Outbound (backend → browser):
      - {"type": "transcription", "payload": "...", "t_sent_ms": ...}
      - {"type": "ai_text_chunk", "payload": "...", "t_sent_ms": ...}
      - {"type": "ai_audio_chunk", "format": "pcm_s16le", "sample_rate": 16000, "payload": "<b64>", "t_sent_ms": ...}
      - {"type": "ai_text_complete", "payload": "...", "t_sent_ms": ...}
      - {"type": "interrupted", "payload": "ack"}
      - {"type": "error", "payload": "..."}
    """

    def __init__(self, client_id: str, sample_rate: int = 16000) -> None:
        super().__init__()
        self._client_id = client_id
        self._sample_rate = sample_rate
        self._full_text_parts: list[str] = []

    async def serialize(self, frame: Frame) -> list[str | bytes]:
        if isinstance(frame, TranscriptionFrame):
            text = (frame.text or "").strip()
            if not text:
                return []
            return [
                json.dumps(
                    {
                        "type": "transcription",
                        "payload": text,
                        "t_sent_ms": _now_ms(),
                    }
                )
            ]

        if isinstance(frame, OutputAudioRawFrame):
            if not frame.audio:
                return []
            b64 = base64.b64encode(frame.audio).decode("ascii")
            return [
                json.dumps(
                    {
                        "type": "ai_audio_chunk",
                        "format": "pcm_s16le",
                        "sample_rate": frame.sample_rate or self._sample_rate,
                        "payload": b64,
                        "t_sent_ms": _now_ms(),
                    }
                )
            ]

        if isinstance(frame, TextFrame) and not isinstance(
            frame, (TTSTextFrame, TranscriptionFrame)
        ):
            text = frame.text or ""
            if text:
                self._full_text_parts.append(text)
                return [
                    json.dumps(
                        {
                            "type": "ai_text_chunk",
                            "payload": text,
                            "t_sent_ms": _now_ms(),
                        }
                    )
                ]
            return []

        if isinstance(frame, TTSTextFrame):
            # ElevenLabs emits TTSTextFrame after consuming TextFrame; track if TextFrame was stripped.
            if not self._full_text_parts and frame.text:
                self._full_text_parts.append(frame.text)
            return []

        if isinstance(frame, LLMFullResponseEndFrame):
            full_text = "".join(self._full_text_parts).strip()
            self._full_text_parts.clear()
            return [
                json.dumps(
                    {
                        "type": "ai_text_complete",
                        "payload": full_text,
                        "t_sent_ms": _now_ms(),
                    }
                )
            ]

        if isinstance(frame, InterruptionFrame):
            self._full_text_parts.clear()
            return [json.dumps({"type": "interrupted", "payload": "ack"})]

        if isinstance(frame, ErrorFrame):
            return [
                json.dumps({"type": "error", "payload": str(frame.error)})
            ]

        return []

    async def deserialize(self, data: str | bytes) -> list[Frame]:
        if isinstance(data, bytes):
            try:
                data = data.decode("utf-8")
            except Exception:
                return []
        try:
            msg: dict[str, Any] = json.loads(data)
        except Exception:
            logger.debug("Ignoring non-JSON WS message from %s", self._client_id)
            return []

        msg_type = msg.get("type", "")
        if msg_type == "interrupt":
            self._full_text_parts.clear()
            return [InterruptionFrame()]

        if msg_type == "text":
            text = (msg.get("data") or "").strip()
            if not text:
                return []
            self._full_text_parts.clear()
            return [
                InterruptionFrame(),
                TranscriptionFrame(
                    text=text, user_id=self._client_id, timestamp=""
                ),
            ]

        if msg_type == "audio":
            audio_b64 = msg.get("data") or ""
            if not audio_b64:
                return []
            try:
                pcm = base64.b64decode(audio_b64)
            except Exception:
                return []
            rate = int(msg.get("sample_rate") or self._sample_rate)
            self._full_text_parts.clear()
            return [
                InterruptionFrame(),
                InputAudioRawFrame(
                    audio=pcm, sample_rate=rate, num_channels=1
                ),
            ]

        return []

