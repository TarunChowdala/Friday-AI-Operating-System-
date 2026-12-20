"""Runtime settings endpoints."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.core.config import get_settings

router = APIRouter()

_ALLOWED_PROVIDERS = {"gemini", "groq", "ollama"}


class RuntimeSettingsPatch(BaseModel):
    llm_provider: str | None = None
    gemini_model: str | None = None
    groq_model: str | None = None
    ollama_model: str | None = None


@router.get("/")
async def get_runtime_settings():
    cfg = get_settings()
    return {
        "app_name": cfg.APP_NAME,
        "version": cfg.APP_VERSION,
        "llm_provider": cfg.LLM_PROVIDER,
        "gemini_model": cfg.GEMINI_MODEL,
        "groq_model": cfg.GROQ_CHAT_MODEL,
        "ollama_model": cfg.OLLAMA_MODEL,
        "whisper_model": cfg.WHISPER_MODEL,
        "tts_engine": cfg.TTS_ENGINE,
        "debug": cfg.DEBUG,
    }


@router.patch("/")
async def update_runtime_settings(payload: RuntimeSettingsPatch):
    """Switch active LLM provider/models in memory (applies to new turns/sessions without restart)."""
    cfg = get_settings()
    updated: dict[str, str] = {}

    if payload.llm_provider is not None:
        provider = payload.llm_provider.strip().lower()
        if provider not in _ALLOWED_PROVIDERS:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid llm_provider {provider!r}. Choose from: {sorted(_ALLOWED_PROVIDERS)}",
            )
        cfg.LLM_PROVIDER = provider
        updated["llm_provider"] = provider

    if payload.gemini_model is not None and payload.gemini_model.strip():
        cfg.GEMINI_MODEL = payload.gemini_model.strip()
        updated["gemini_model"] = cfg.GEMINI_MODEL

    if payload.groq_model is not None and payload.groq_model.strip():
        model = payload.groq_model.strip()
        cfg.GROQ_CHAT_MODEL = model
        cfg.GROQ_MODEL = model
        updated["groq_model"] = model

    if payload.ollama_model is not None and payload.ollama_model.strip():
        cfg.OLLAMA_MODEL = payload.ollama_model.strip()
        updated["ollama_model"] = cfg.OLLAMA_MODEL

    return {
        "updated": updated,
        "llm_provider": cfg.LLM_PROVIDER,
        "gemini_model": cfg.GEMINI_MODEL,
        "groq_model": cfg.GROQ_CHAT_MODEL,
        "ollama_model": cfg.OLLAMA_MODEL,
    }
