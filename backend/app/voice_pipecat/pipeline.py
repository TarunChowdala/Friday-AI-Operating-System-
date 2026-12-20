"""Pipecat voice pipeline: Browser PCM WS → Groq STT turbo → Groq LLM + Memory → ElevenLabs WS TTS."""
from __future__ import annotations

import asyncio
import io
import re
import time
from typing import Any

from fastapi import WebSocket

from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    TextFrame,
    TranscriptionFrame,
    TTSTextFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.elevenlabs.tts import ElevenLabsTTSService, ElevenLabsTTSSettings
from pipecat.services.groq.llm import GroqLLMService, GroqLLMSettings
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)

from app.core.audio_pcm import pcm16_to_wav
from app.core.config import get_settings
from app.core.logger import get_logger
from app.managers.session_manager import session_manager
from app.prompts.system_prompt import get_system_prompt
from app.voice_pipecat.serializer import JarvisFrameSerializer
from app.voice_pipecat.tools_bridge import JarvisToolRegistry

logger = get_logger(__name__)

_STT_PROMPT = "JARVIS, Youtube, Amazon, Spotify, Terminal, Chrome, Google, Tarun"
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
_STAGE_DIR_RE = re.compile(r"\((?:pause|sighs?|chuckles?|laughs?|beat)\)", re.I)

_VOICE_RUNTIME_GUARD = (
    "RUNTIME NOTE: Keep spoken responses concise (1-2 natural sentences) unless asked for detail. "
    "Use your tools immediately when Tarun asks to search Google/web (`web_search`), open apps/websites, "
    "run terminal commands, inspect/control the desktop (`jucce_*`), or interact with files/camera/media. "
    "After a tool returns data, summarize the result naturally in 1-2 spoken sentences—never read raw JSON, "
    "URLs, or markdown. Never claim an action succeeded unless the tool output confirms it, and NEVER invent "
    "links, files, or results."
)


def _sanitize_tts_text(text: str) -> str:
    cleaned = _URL_RE.sub("", text)
    cleaned = _STAGE_DIR_RE.sub("", cleaned)
    cleaned = re.sub(r"[`*_~#]+", "", cleaned)
    return cleaned


class BrowserUtteranceSTTProcessor(FrameProcessor):
    """Transcribes each complete VAD utterance sent by the browser via Groq Whisper turbo.

    Uses a single persistent AsyncGroq client (with a fast timeout and local
    Faster-Whisper fallback) so browser-segmented audio has zero race conditions.
    """

    def __init__(self, client_id: str) -> None:
        super().__init__()
        self._client_id = client_id
        cfg = get_settings()
        self._groq_client = None
        if cfg.GROQ_API_KEY:
            from groq import AsyncGroq

            self._groq_client = AsyncGroq(api_key=cfg.GROQ_API_KEY)
        self._local_whisper = None

    def _run_local_fallback(self, wav_bytes: bytes) -> str:
        from faster_whisper import WhisperModel

        if self._local_whisper is None:
            cfg = get_settings()
            self._local_whisper = WhisperModel(
                cfg.WHISPER_MODEL or "base", device="cpu", compute_type="int8"
            )
        segs, _ = self._local_whisper.transcribe(
            io.BytesIO(wav_bytes),
            beam_size=2,
            language="en",
            initial_prompt=_STT_PROMPT,
        )
        return " ".join(s.text for s in segs).strip()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if not isinstance(frame, InputAudioRawFrame):
            await self.push_frame(frame, direction)
            return

        if not frame.audio or len(frame.audio) < 500:
            return

        t0 = time.perf_counter()
        wav = pcm16_to_wav(frame.audio)
        text = ""
        engine = "local"

        if self._groq_client is not None:
            try:
                res = await asyncio.wait_for(
                    self._groq_client.audio.transcriptions.create(
                        file=("audio.wav", wav, "audio/wav"),
                        model="whisper-large-v3-turbo",
                        response_format="json",
                        language="en",
                        prompt=_STT_PROMPT,
                    ),
                    timeout=2.0,
                )
                text = res.text.strip()
                engine = "groq-turbo"
            except Exception as e:
                logger.warning("Pipecat Groq STT fallback (%s)", e)

        if not text:
            try:
                text = await asyncio.to_thread(self._run_local_fallback, wav)
                engine = "local"
            except Exception as e:
                logger.error("Pipecat local STT failed: %s", e)
                return

        ms = int((time.perf_counter() - t0) * 1000)
        logger.info("⏱️ [PIPECAT STT] %s in %dms: '%s'", engine, ms, text)
        if text:
            await self.push_frame(
                TranscriptionFrame(
                    text=text, user_id=self._client_id, timestamp=""
                ),
                direction,
            )


class JarvisContextBridge(FrameProcessor):
    """Hydrates Redis/Postgres episodic memory and dynamically scoped tools into Pipecat's shared LLMContext."""

    def __init__(
        self,
        client_id: str,
        shared_context: LLMContext,
        tool_registry: JarvisToolRegistry,
    ) -> None:
        super().__init__()
        self._client_id = client_id
        self._shared_context = shared_context
        self._tool_registry = tool_registry

    async def _update_context(self, user_text: str) -> LLMContext:
        messages: list[dict[str, Any]] = []
        try:
            data = await session_manager.get_or_create(self._client_id)
            system = get_system_prompt()
            if data.get("episodic_memories"):
                system += f"\n\n{session_manager.format_episodic_context(data)}"
            ws_block = session_manager.format_workspace_context(data)
            if ws_block:
                system += f"\n\n{ws_block}"
            system += f"\n\n{_VOICE_RUNTIME_GUARD}"
            messages.append({"role": "system", "content": system})
            for m in (data.get("messages") or [])[-8:]:
                role = m.get("role")
                content = m.get("content") or ""
                if role in ("user", "assistant", "system") and content:
                    messages.append({"role": role, "content": content})
        except Exception as e:
            logger.warning("Pipecat session hydrate fallback: %s", e)
            messages = [
                {"role": "system", "content": f"{get_system_prompt()}\n\n{_VOICE_RUNTIME_GUARD}"},
                {"role": "user", "content": user_text},
            ]
        tools_schema = self._tool_registry.select_tools_schema(user_text)
        self._shared_context.set_messages(messages)
        self._shared_context.set_tools(tools_schema)
        self._shared_context.set_tool_choice("auto")
        return self._shared_context

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if not isinstance(frame, TranscriptionFrame):
            await self.push_frame(frame, direction)
            return

        user_text = (frame.text or "").strip()
        if not user_text:
            return

        # Echo transcription immediately so the UI switches to "thinking".
        await self.push_frame(frame, direction)

        try:
            await session_manager.append_message(self._client_id, "user", user_text)
        except Exception as e:
            logger.warning("Pipecat append_user failed: %s", e)

        ctx = await self._update_context(user_text)
        logger.info(
            "⏱️ [PIPECAT BRAIN] Dispatching %d msgs (%d tools) for client=%s",
            len(ctx.messages),
            len(ctx.tools.standard_tools) if ctx.tools and hasattr(ctx.tools, "standard_tools") else 0,
            self._client_id,
        )
        await self.push_frame(LLMContextFrame(context=ctx), direction)


class TTSSanitizerProcessor(FrameProcessor):
    """Strips markdown, raw URLs, and stage directions before ElevenLabs WS TTS."""

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TextFrame) and not isinstance(
            frame, (TTSTextFrame, TranscriptionFrame)
        ):
            cleaned = _sanitize_tts_text(frame.text or "")
            if not cleaned:
                return
            await self.push_frame(TextFrame(text=cleaned), direction)
            return
        await self.push_frame(frame, direction)


class AssistantRecorderProcessor(FrameProcessor):
    """Records streamed assistant text back into Redis session memory."""

    def __init__(self, client_id: str) -> None:
        super().__init__()
        self._client_id = client_id
        self._parts: list[str] = []

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, InterruptionFrame):
            self._parts.clear()
        elif isinstance(frame, TextFrame) and not isinstance(
            frame, (TTSTextFrame, TranscriptionFrame)
        ):
            if frame.text:
                self._parts.append(frame.text)
        elif isinstance(frame, TTSTextFrame) and not self._parts and frame.text:
            self._parts.append(frame.text)
        elif isinstance(frame, LLMFullResponseEndFrame):
            full = "".join(self._parts).strip()
            self._parts.clear()
            if full:
                logger.info("🤖 [PIPECAT BOT] %s", full)
                try:
                    await session_manager.append_message(
                        self._client_id, "assistant", full
                    )
                except Exception as e:
                    logger.warning("Pipecat append_bot failed: %s", e)

        await self.push_frame(frame, direction)


def _build_pipecat_llm(cfg: Any) -> tuple[Any, str]:
    """Select Pipecat LLM from LLM_PROVIDER (gemini | groq | ollama) with zero extra installs."""
    provider = (cfg.LLM_PROVIDER or "gemini").strip().lower()

    if provider == "gemini" and cfg.GEMINI_API_KEY:
        model = cfg.GEMINI_MODEL or "gemini-3.8-flash"
        llm = OpenAILLMService(
            api_key=cfg.GEMINI_API_KEY,
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            settings=OpenAILLMService.Settings(model=model, temperature=0.6),
        )
        return llm, f"gemini/{model}"

    if provider == "ollama":
        model = cfg.OLLAMA_MODEL or "llama3.2"
        base = (cfg.OLLAMA_BASE_URL or "http://localhost:11434").rstrip("/") + "/v1"
        llm = OpenAILLMService(
            api_key="ollama",
            base_url=base,
            settings=OpenAILLMService.Settings(model=model, temperature=0.6),
        )
        return llm, f"ollama/{model}"

    if cfg.GROQ_API_KEY:
        model = getattr(cfg, "GROQ_CHAT_MODEL", None) or cfg.GROQ_MODEL
        llm = GroqLLMService(
            api_key=cfg.GROQ_API_KEY,
            settings=GroqLLMSettings(
                model=model,
                temperature=0.6,
                reasoning_effort="low",
            ),
        )
        return llm, f"groq/{model}"

    raise RuntimeError(
        f"No valid API key configured for LLM_PROVIDER={provider!r} (set GEMINI_API_KEY or GROQ_API_KEY)."
    )


async def run_pipecat_session(websocket: WebSocket, client_id: str) -> None:
    """Run one concurrent Pipecat voice session for a connected browser WebSocket."""
    cfg = get_settings()
    if not cfg.ELEVENLABS_API_KEY:
        raise RuntimeError("ELEVENLABS_API_KEY is required for ElevenLabs WebSocket TTS.")

    sample_rate = 16000
    serializer = JarvisFrameSerializer(client_id=client_id, sample_rate=sample_rate)

    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_in_sample_rate=sample_rate,
            audio_out_enabled=True,
            audio_out_sample_rate=sample_rate,
            audio_out_10ms_chunks=4,
            add_wav_header=False,
            serializer=serializer,
        ),
    )

    utterance_stt = BrowserUtteranceSTTProcessor(client_id=client_id)
    tool_registry = JarvisToolRegistry(client_id=client_id)
    shared_context = LLMContext(
        messages=[], tools=tool_registry.select_tools_schema("")
    )
    context_agg = LLMContextAggregatorPair(shared_context)
    jarvis_bridge = JarvisContextBridge(
        client_id=client_id,
        shared_context=shared_context,
        tool_registry=tool_registry,
    )

    llm, llm_label = _build_pipecat_llm(cfg)
    llm.register_function(
        None,
        tool_registry.handle_function_call,
        timeout_secs=30.0,
    )

    tts_sanitizer = TTSSanitizerProcessor()

    tts = ElevenLabsTTSService(
        api_key=cfg.ELEVENLABS_API_KEY,
        sample_rate=sample_rate,
        stop_frame_timeout_s=8.0,
        settings=ElevenLabsTTSSettings(
            voice=cfg.ELEVENLABS_VOICE_ID,
            model=cfg.ELEVENLABS_MODEL_ID,
            stability=0.5,
            similarity_boost=0.75,
        ),
    )

    recorder = AssistantRecorderProcessor(client_id=client_id)

    pipeline = Pipeline(
        [
            transport.input(),
            utterance_stt,
            jarvis_bridge,
            llm,
            tts_sanitizer,
            tts,
            recorder,
            transport.output(),
            context_agg.assistant(),
        ]
    )

    task = PipelineTask(
        pipeline,
        params=PipelineParams(
            audio_in_sample_rate=sample_rate,
            audio_out_sample_rate=sample_rate,
            enable_metrics=True,
            enable_usage_metrics=False,
        ),
    )

    @transport.event_handler("on_client_disconnected")
    async def _on_disconnected(_transport, _ws):
        logger.info("Pipecat client disconnected: %s", client_id)
        await task.cancel()

    runner = PipelineRunner(handle_sigint=False, handle_sigterm=False)
    try:
        await session_manager.get_or_create(client_id)
    except Exception as e:
        logger.warning("Pipecat initial session hydrate skipped: %s", e)

    logger.info(
        "Pipecat session started client=%s llm=%s tts_model=%s",
        client_id,
        llm_label,
        cfg.ELEVENLABS_MODEL_ID,
    )
    try:
        await runner.run(task)
    finally:
        try:
            await session_manager.end_session(client_id)
        except Exception as e:
            logger.debug("Pipecat end_session skipped: %s", e)
        logger.info("Pipecat session ended client=%s", client_id)
