from typing import Any, Dict, List, Optional
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from scripts.api.character import load_character_config_sync
from scripts.db import conversation_repo
from scripts.services.decision_service import DecisionServiceError, evaluate_decision
from scripts.services.rag_service import RAGServiceError, get_chunks_by_ids
from scripts.utils.config import format_error_for_client
from scripts.utils.logger import PipelineLogger

router = APIRouter()

class EvalMessageRequest(BaseModel):
    conversation_id: str
    chunk_ids: List[str] = Field(default_factory=list)
    response: str
    min_confidence: Optional[float] = None

def _extract_chunk_metadata(chunk: Dict[str, Any]) -> Dict[str, Any]:
    meta = dict(chunk.get("metadata") or {})
    for key, val in chunk.items():
        if key in ("id", "chunk_id", "text", "text_content", "metadata", "pov", "vector_index"):
            continue
        if key not in meta and val is not None:
            meta[key] = val
    return meta

@router.post("/eval_message")
def eval_message(body: EvalMessageRequest):
    if not body.response or not body.response.strip():
        raise HTTPException(status_code=400, detail="Missing response text")

    conv = conversation_repo.get_conversation(body.conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    character_id = conv.get("character_id")
    try:
        char_config = load_character_config_sync(character_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        PipelineLogger.error(f"Failed to load character '{character_id}' in eval_message", e)
        raise HTTPException(
            status_code=500,
            detail=format_error_for_client(str(e), "Failed to load character configuration."),
        )

    rag_scheme = (char_config.get("info") or {}).get("rag", {}).get("ragScheme")

    if not body.chunk_ids:
        return {
            "conversation_id": body.conversation_id,
            "character_id": character_id,
            "rag_scheme": rag_scheme,
            "selected_chunks": [],
            "metadata": [],
            "evaluations": [],
        }

    if not rag_scheme:
        raise HTTPException(
            status_code=400,
            detail=f"Character '{character_id}' has no RAG scheme configured.",
        )

    try:
        chunks = get_chunks_by_ids(rag_scheme, body.chunk_ids)
    except RAGServiceError as e:
        PipelineLogger.error("RAG chunk lookup failed in eval_message", e)
        raise HTTPException(
            status_code=400,
            detail=format_error_for_client(f"RAG error: {e}", "Failed to look up RAG chunks."),
        )

    if not chunks:
        return {
            "conversation_id": body.conversation_id,
            "character_id": character_id,
            "rag_scheme": rag_scheme,
            "selected_chunks": [],
            "metadata": [],
            "evaluations": [],
        }

    choices: Dict[str, str] = {}
    chunks_by_id: Dict[str, Dict[str, Any]] = {}
    for chunk in chunks:
        cid = str(chunk.get("id") or chunk.get("chunk_id"))
        meta = _extract_chunk_metadata(chunk)
        title = meta.get("title") or cid
        text = (chunk.get("text") or chunk.get("text_content") or "").strip()
        choices[cid] = f"{title}: {text}" if title != cid else text
        chunks_by_id[cid] = chunk
    choices["none"] = "None of the candidate chunks are mentioned, recommended, or used in the response."

    try:
        evaluations = evaluate_decision(
            instruction="Which candidate chunk is the assistant response recommending, describing, or based on? Select 'none' if none apply.",
            choices=choices,
            message=body.response.strip(),
        )
    except DecisionServiceError as e:
        PipelineLogger.error("Jev evaluation failed in eval_message", e)
        raise HTTPException(
            status_code=503,
            detail=format_error_for_client(
                f"Decision service error: {e}",
                "The decision evaluation service is not working right now.",
            ),
        )
    except Exception as e:
        PipelineLogger.error("Unexpected error in eval_message", e)
        raise HTTPException(
            status_code=500,
            detail=format_error_for_client(str(e), "Failed to evaluate message chunks."),
        )

    selected_chunks = []
    selected_metadata = []
    seen_ids = set()

    for ev in evaluations:
        choice_id = ev.get("choice")
        confidence = ev.get("confidence")
        if not choice_id or choice_id == "none" or choice_id not in chunks_by_id:
            continue
        if body.min_confidence is not None and confidence is not None and confidence < body.min_confidence:
            continue
        if choice_id in seen_ids:
            continue
        seen_ids.add(choice_id)

        chunk = chunks_by_id[choice_id]
        chunk_meta = _extract_chunk_metadata(chunk)
        selected_metadata.append(chunk_meta)
        selected_chunks.append({
            "id": choice_id,
            "confidence": confidence,
            "metadata": chunk_meta,
        })

    return {
        "conversation_id": body.conversation_id,
        "character_id": character_id,
        "rag_scheme": rag_scheme,
        "selected_chunks": selected_chunks,
        "metadata": selected_metadata,
        "evaluations": evaluations,
    }