from typing import Any, Dict, Iterator, Optional, Tuple

def is_empty_pov(pov: Any) -> bool:
    return pov is None or str(pov).strip().lower() in ["none", "null", ""]

def extract_chunk_id_and_text(chunk: Any, default_id: str = "") -> Tuple[str, str]:
    if isinstance(chunk, dict):
        chunk_id = chunk.get("chunk_id") or chunk.get("id") or default_id
        text_val = chunk.get("text_content") or chunk.get("text") or ""
        return chunk_id, text_val
    return default_id, str(chunk)

def iter_history_turns(history: list) -> Iterator[Tuple[str, str]]:
    for turn in history:
        if isinstance(turn, str):
            yield "user", turn
        elif isinstance(turn, dict):
            role = turn.get("role", "user")
            text = turn.get("text", turn.get("content", ""))
            yield role, text

def format_recent_turns(history: Optional[list], limit: int) -> str:
    """Render the last `limit` turns as a 'Recent conversation:' block ('' when there are none)."""
    lines = []
    for turn in (history or [])[-limit:]:
        if isinstance(turn, dict):
            role = turn.get("role", "user")
            if role == "character":
                role = "assistant"
            content = (turn.get("content") or turn.get("text") or "").strip()
            if content:
                lines.append(f"{role}: {content}")
        elif isinstance(turn, str) and turn.strip():
            lines.append(f"user: {turn.strip()}")
    return "Recent conversation:\n" + "\n".join(lines) if lines else ""

def resolve_choice(
    selected_option: Optional[str],
    option_to_target: Dict[str, str],
    special_key: Optional[str] = None,
) -> Optional[str]:
    """Map a decision-service answer onto a target id.

    Matches, in order: `special_key` (case-insensitive), exact option name, exact target id,
    then case-insensitive option name and target id. Returns None when nothing matches.
    """
    if not selected_option:
        return None
    cleaned = selected_option.strip().strip("'").strip('"')
    cleaned_lower = cleaned.lower()

    if special_key and cleaned_lower == special_key.lower():
        return special_key
    if cleaned in option_to_target:
        return option_to_target[cleaned]
    if cleaned in option_to_target.values():
        return cleaned
    for opt_name, target_id in option_to_target.items():
        if opt_name.lower() == cleaned_lower:
            return target_id
    for target_id in option_to_target.values():
        if target_id.lower() == cleaned_lower:
            return target_id
    return None