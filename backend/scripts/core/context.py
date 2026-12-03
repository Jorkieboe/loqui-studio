from pydantic import BaseModel, Field
from typing import List, Dict, Any, Optional

class SessionState(BaseModel):
    active_node_id: Optional[str] = None
    history: List[Dict[str, str]] = Field(default_factory=list)
    active_flow_id: Optional[str] = "main"
    open_topics: List[Dict[str, Any]] = Field(default_factory=list)
    last_retrieved_chunks: Optional[List[Any]] = Field(default_factory=list)
    bridge_turns: int = 0
    seen_chunk_counts: Dict[str, int] = Field(default_factory=dict)
    last_rag_mode: Optional[str] = None
    optional_last_turn_by_node: Dict[str, int] = Field(default_factory=dict)
    optional_last_any_turn: Optional[int] = None
    optional_global_blocked_until: Optional[int] = None

class DraftConfig(BaseModel):
    info: Dict[str, Any] = Field(default_factory=dict)
    prompts: Dict[str, Any] = Field(default_factory=dict)
    layout: Dict[str, Any] = Field(default_factory=dict)

class EphemeralPayload(BaseModel):
    draft_config: DraftConfig
    session_state: SessionState
    user_input: str