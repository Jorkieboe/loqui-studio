import os
import logging
from typing import List, Dict, Any, Optional, Tuple
from dotenv import load_dotenv

from scripts.services.decision_service import evaluate_decision, evaluate_decisions
from scripts.utils.logger import PipelineLogger

load_dotenv()

logger = logging.getLogger(__name__)

def build_intent_tools(
    reactive_nodes: List[Dict[str, Any]],
    active_flow: str = "main",
    open_topics: Optional[List[Dict[str, Any]]] = None
) -> List[Dict[str, Any]]:
    tools = []
    shelved_flow_ids = {}
    if open_topics:
        for topic in open_topics:
            flow_id = topic.get("flow_id")
            flow_label = topic.get("flow_label") or flow_id
            if flow_id:
                shelved_flow_ids[flow_id] = flow_label

    for node in reactive_nodes:
        node_id = node.get("id")
        if not node_id or (active_flow and active_flow != "main" and node_id == active_flow):
            continue

        trigger_intent = node.get("trigger_intent", f"User intent for {node_id}")

        if node_id in shelved_flow_ids:
            shelved_label = shelved_flow_ids[node_id]
            description = (
                f"{trigger_intent}. "
                f"Also select this if the user wants to resume or return to the previously discussed topic '{shelved_label}'."
            )
        elif node.get("mode") == "standalone":
            description = (
                f"{trigger_intent}. "
                "Standalone per-turn trigger: select this every time the latest user message matches this intent, even on consecutive turns."
            )
        else:
            description = trigger_intent

        tools.append({
            "type": "function",
            "function": {
                "name": node_id,
                "description": description,
                "parameters": {
                    "type": "object",
                    "properties": {}
                }
            }
        })

    resume_desc = (
        f"Select this to continue the current conversation (currently in flow '{active_flow}') ONLY if the latest user message does not match any reactive or standalone node. "
        "Do NOT select this if the user is agreeing to return to or asking about a previously shelved open topic."
        if active_flow and active_flow != "main"
        else "Select this if the user is continuing the current conversation or answering the assistant's flow question without matching any reactive or standalone node."
    )

    tools.append({
        "type": "function",
        "function": {
            "name": "resume_current_flow",
            "description": resume_desc,
            "parameters": {
                "type": "object",
                "properties": {}
            }
        }
    })

    return tools

def build_jev_choice_schema(
    reactive_nodes: List[Dict[str, Any]],
    active_flow: str = "main",
    open_topics: Optional[List[Dict[str, Any]]] = None
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    shelved_flow_ids = {}
    if open_topics:
        for topic in open_topics:
            flow_id = topic.get("flow_id")
            flow_label = topic.get("flow_label") or flow_id
            if flow_id:
                shelved_flow_ids[flow_id] = flow_label

    criteria: Dict[str, str] = {}
    option_to_node_id: Dict[str, str] = {}

    for node in reactive_nodes:
        node_id = node.get("id")
        if not node_id or (active_flow and active_flow != "main" and node_id == active_flow):
            continue

        base_name = (node.get("displayName") or node.get("label") or node_id).strip()
        option_name = base_name if base_name not in criteria else f"{base_name} ({node_id})"
        trigger_intent = (node.get("trigger_intent") or f"User intent for {base_name}").strip()

        if node_id in shelved_flow_ids:
            shelved_label = shelved_flow_ids[node_id]
            description = (
                f"{trigger_intent} "
                f"(Also select this if the user wants to resume or accepts returning to the previously discussed topic '{shelved_label}'.)"
            )
        elif node.get("mode") == "standalone":
            description = (
                f"{trigger_intent} "
                "(Standalone per-turn trigger: select this every time the latest user message matches this intent, even if it already triggered on the previous turn.)"
            )
        else:
            description = trigger_intent

        criteria[option_name] = description
        option_to_node_id[option_name] = node_id

    resume_desc = (
        f"Continue the current conversation flow ('{active_flow}') ONLY if the latest user message does NOT match any reactive or standalone node above and is not returning to a shelved topic."
        if active_flow and active_flow != "main"
        else "Continue the current conversation flow or answer the assistant's flow question ONLY if the latest user message does NOT match any reactive or standalone node above."
    )
    resume_key = "resume_current_flow" if "resume_current_flow" not in criteria else "resume_current_flow (default)"
    criteria[resume_key] = resume_desc
    option_to_node_id[resume_key] = "resume_current_flow"

    schema = {
        "new_choice_1": {
            "type": "choice",
            "instructions": (
                "Classify the latest user message. Always select a matching reactive or standalone node if the latest user message triggers its condition, "
                "even if that same standalone node already triggered on the previous turn. Only select 'resume_current_flow' when the latest user message "
                "continues the underlying flow without matching any reactive or standalone node."
            ),
            "criteria": criteria
        }
    }
    return schema, option_to_node_id

def build_intent_state(
    user_input: str,
    history: List[Dict[str, Any]],
    active_flow: str = "main",
    open_topics: Optional[List[Dict[str, Any]]] = None
) -> str:
    parts = [f"Active flow: {active_flow or 'main'}"]

    if open_topics:
        topic_list = ", ".join(
            f"{t.get('flow_label') or t.get('flow_id')} (node: {t.get('flow_id')})"
            for t in open_topics
            if t.get("flow_id")
        )
        if topic_list:
            parts.append(f"Shelved open topics awaiting return: {topic_list}")

    recent_turns = []
    if history:
        for turn in history[-6:]:
            if isinstance(turn, dict):
                role = turn.get("role", "user")
                if role == "character":
                    role = "assistant"
                content = (turn.get("content") or turn.get("text") or "").strip()
                if content:
                    recent_turns.append(f"{role}: {content}")
            elif isinstance(turn, str) and turn.strip():
                recent_turns.append(f"user: {turn.strip()}")

    if recent_turns:
        parts.append("Recent conversation:\n" + "\n".join(recent_turns))

    parts.append(f"Latest user message: {user_input}")
    return "\n\n".join(parts)

def resolve_jev_choice(selected_option: Optional[str], option_to_node_id: Dict[str, str]) -> Optional[str]:
    if not selected_option:
        return None

    cleaned = selected_option.strip().strip("'").strip('"')
    if cleaned in option_to_node_id:
        return option_to_node_id[cleaned]
    if cleaned in option_to_node_id.values():
        return cleaned

    cleaned_lower = cleaned.lower()
    for opt_name, node_id in option_to_node_id.items():
        if opt_name.lower() == cleaned_lower:
            return node_id
    for node_id in option_to_node_id.values():
        if node_id.lower() == cleaned_lower:
            return node_id

    return None

def _fallback_intent_match(
    user_input: str,
    reactive_nodes: List[Dict[str, Any]],
    active_flow: str = "main",
    open_topics: Optional[List[Dict[str, Any]]] = None
) -> str:
    input_lower = user_input.lower()

    if open_topics:
        for topic in reversed(open_topics):
            flow_id = topic.get("flow_id")
            flow_label = (topic.get("flow_label") or "").lower()
            label_words = [w for w in flow_label.replace("&", " ").replace(",", " ").split() if len(w) > 3]
            resumption_terms = ["yes", "sure", "return", "back", "previous", "that", "tell me about", "restaurant", "food", "dinner"]
            wants_resume = any(t in input_lower for t in resumption_terms)
            matches_label = any(w in input_lower or w.rstrip("s") in input_lower for w in label_words) if label_words else False

            if wants_resume and (matches_label or len(open_topics) == 1):
                matched = next((n for n in reactive_nodes if n.get("id") == flow_id), None)
                if matched:
                    return flow_id

    best_match = None
    best_score = 0

    for node in reactive_nodes:
        node_id = node.get("id")
        if node_id == active_flow:
            continue

        trigger = (node.get("trigger_intent") or "").lower()
        label = (node.get("flow_label") or "").lower()

        keywords = set(w for w in (trigger + " " + label).replace(".", " ").replace(",", " ").split() if len(w) > 3)
        score = sum(1 for kw in keywords if kw in input_lower)

        if score > best_score:
            best_score = score
            best_match = node_id

    if best_score > 0 and best_match:
        return best_match

    return "resume_current_flow"

def evaluate_intent(
    user_input: str,
    history: List[Dict[str, Any]],
    reactive_nodes: List[Dict[str, Any]],
    active_flow: str = "main",
    open_topics: Optional[List[Dict[str, Any]]] = None
) -> str:
    if not reactive_nodes:
        return "resume_current_flow"

    jev_schema, option_to_node_id = build_jev_choice_schema(
        reactive_nodes=reactive_nodes,
        active_flow=active_flow,
        open_topics=open_topics,
    )
    available_options = list(option_to_node_id.keys())
    api_key = os.environ.get("JEV_API_KEY")

    if api_key:
        state = build_intent_state(
            user_input=user_input,
            history=history,
            active_flow=active_flow,
            open_topics=open_topics,
        )
        question_cfg = jev_schema["new_choice_1"]

        PipelineLogger.llm_status(
            f"Jev Intent Dispatcher invoking Jev | active_flow='{active_flow}' | options={available_options}"
        )
        try:
            evaluations = evaluate_decision(
                instruction=question_cfg["instructions"],
                choices=question_cfg["criteria"],
                message=state,
                question_key="new_choice_1",
            )
            selected_option = evaluations[0]["choice"] if evaluations else None
            resolved_node = resolve_jev_choice(selected_option, option_to_node_id)
            PipelineLogger.llm_status(
                f"Jev Intent raw evaluations: {evaluations} | selected_option='{selected_option}' -> '{resolved_node}'"
            )

            if resolved_node:
                PipelineLogger.llm_status(
                    f"Jev Intent Dispatcher selected option '{selected_option}' -> '{resolved_node}' | Options: {available_options}"
                )
                return resolved_node

            raise RuntimeError(
                f"Jev returned unrecognized choice '{selected_option}'. Expected one of: {available_options}. Evaluations: {evaluations}"
            )
        except Exception as e:
            PipelineLogger.error("Jev intent decision failed", e)
            raise

    fallback_intent = _fallback_intent_match(
        user_input,
        reactive_nodes,
        active_flow=active_flow,
        open_topics=open_topics,
    )
    PipelineLogger.llm_status(
        f"JEV_API_KEY not found in environment. Intent Dispatcher fallback evaluated: '{fallback_intent}' | Options: {available_options}"
    )
    return fallback_intent

def evaluate_bridge_turn(
    user_input: str,
    history: List[Dict[str, Any]],
    bridge_node: Dict[str, Any],
    last_rag_mode: Optional[str] = None,
    bridge_turns: int = 1,
    max_turns: int = 2,
    after_max_turns: bool = False,
    need_action_decision: bool = True,
    need_chunk_decision: bool = False,
) -> Dict[str, str]:
    result = {"bridge_action": "continue", "chunk_mode": "reuse"}
    if not need_action_decision and not need_chunk_decision:
        return result

    parts = [
        f"Current bridge node: {bridge_node.get('displayName') or bridge_node.get('id')}",
        f"Bridge turn: {bridge_turns} (max_turns: {max_turns}, exceeded: {after_max_turns})",
        f"Last turn RAG mode: {last_rag_mode or 'none'}",
    ]

    recent_turns = []
    if history:
        for turn in history[-4:]:
            if isinstance(turn, dict):
                role = turn.get("role", "user")
                if role == "character":
                    role = "assistant"
                content = (turn.get("content") or turn.get("text") or "").strip()
                if content:
                    recent_turns.append(f"{role}: {content}")
            elif isinstance(turn, str) and turn.strip():
                recent_turns.append(f"user: {turn.strip()}")
    if recent_turns:
        parts.append("Recent conversation:\n" + "\n".join(recent_turns))

    parts.append(f"Latest user message: {user_input}")
    state = "\n\n".join(parts)

    questions: Dict[str, Dict[str, Any]] = {}
    if need_action_decision:
        if after_max_turns:
            action_criteria = {
                "continue": "The user is still actively engaging with this topic by asking a concrete follow-up question, rejecting a suggestion, or stating a new preference/constraint to get a better match.",
                "redirect": "The conversation on this topic is winding down, satisfied, passive (e.g. thanks, okay, short reaction), or ready to move on.",
            }
            action_instruction = "Max follow-up turns on this topic have been reached. Is the user still actively continuing or refining their request on this topic, or should the conversation redirect?"
        else:
            action_criteria = {
                "continue": "The user is asking a follow-up question, rejecting a suggestion, refining their preferences, or continuing to engage with the current topic.",
                "redirect": "The user is clearly finished with this topic, saying thanks/okay/goodbye, or signaling they want to move on.",
            }
            action_instruction = "Should the assistant stay on the current topic to handle the user's follow-up or preference, or redirect onward?"
        questions["bridge_action"] = {
            "type": "choice",
            "instructions": action_instruction,
            "criteria": action_criteria,
        }

    if need_chunk_decision:
        questions["chunk_mode"] = {
            "type": "choice",
            "instructions": (
                "Decide whether to reuse cached knowledge ('reuse') or fetch new knowledge ('fetch'). "
                "Positively favor 'reuse' whenever the user is deepening or asking follow-up questions about the current topic, place, or option "
                "(especially when the last turn ran 'fetch'). Only choose 'fetch' if the user switches to a different topic/option, rejects the current suggestion, "
                "or the assistant previously indicated it lacked the information."
            ),
            "criteria": {
                "reuse": (
                    "The user is deepening, exploring, or asking follow-up details (e.g. who, when, where, why, or how) about the same topic, place, or option "
                    "already being discussed (especially when the last turn ran 'fetch'), OR is only making a brief reaction or closing remark."
                ),
                "fetch": (
                    "The user rejects the assistant's suggestion, asks for different or additional options, names a new place or topic, "
                    "introduces a new preference/constraint for a different recommendation, or the assistant previously stated it lacked the information "
                    "(especially when the last turn was 'reuse')."
                ),
            },
        }

    PipelineLogger.llm_status(
        f"Jev Bridge Evaluator invoking Jev | questions={list(questions.keys())} | bridge_turns={bridge_turns}/{max_turns}"
    )
    evaluations = evaluate_decisions(questions=questions, message=state)
    if need_action_decision:
        action_eval = evaluations.get("bridge_action") or []
        chosen_action = (action_eval[0].get("choice") or "").strip().lower() if action_eval else ""
        if chosen_action in ("continue", "redirect"):
            result["bridge_action"] = chosen_action
        else:
            raise RuntimeError(f"Jev returned unrecognized bridge_action '{chosen_action}': {action_eval}")

    if need_chunk_decision:
        chunk_eval = evaluations.get("chunk_mode") or []
        chosen_chunk = (chunk_eval[0].get("choice") or "").strip().lower() if chunk_eval else ""
        if chosen_chunk in ("reuse", "fetch"):
            result["chunk_mode"] = chosen_chunk
        else:
            raise RuntimeError(f"Jev returned unrecognized chunk_mode '{chosen_chunk}': {chunk_eval}")

    PipelineLogger.llm_status(f"Jev Bridge Evaluator result: {result} (after_max_turns={after_max_turns})")
    return result