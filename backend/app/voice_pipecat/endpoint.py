"""FastAPI WebSocket router for the side-by-side Pipecat voice pipeline."""
from __future__ import annotations

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core.logger import get_logger
from app.voice_pipecat.pipeline import run_pipecat_session

router = APIRouter()
logger = get_logger(__name__)


@router.websocket("/{client_id}")
async def pipecat_websocket_endpoint(websocket: WebSocket, client_id: str) -> None:
    await websocket.accept()
    try:
        await run_pipecat_session(websocket, client_id)
    except WebSocketDisconnect:
        logger.info("Pipecat WS disconnected: %s", client_id)
    except Exception:
        logger.exception("Pipecat WS error for client %s", client_id)
        try:
            await websocket.close(code=1011)
        except Exception:
            pass

