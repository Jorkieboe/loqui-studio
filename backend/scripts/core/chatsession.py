import os
import logging
from typing import Any, Dict, Optional
from scripts.services.decision_service import evaluate_decision, DecisionServiceError
from scripts.services.llm_service import api_request, LLMServiceError
from scripts.utils.logger import PipelineLogger

logger = logging.getLogger(__name__)

FLOW_NODE_TYPES = ("start-node", "loop-node", "loop", "cycle-node", "cycle", "end-node", "end")

def extract_target(item):
    return item.get("target") if isinstance(item, dict) else item

def find_node_by_id(var_prompt: list, node_id: str) -> dict | None:
    if not node_id:
        return None
    return next((n for n in var_prompt if n.get("id") == node_id), None)

def _normalize_next_list(node: dict) -> list:
    next_list = node.get("next", [])
    if isinstance(next_list, dict):
        return [next_list]
    if isinstance(next_list, list):
        return next_list
    return []

def _is_flow_node(node: dict) -> bool:
    return (
        (node.get("node_class") == "flow" or
        node.get("type") in FLOW_NODE_TYPES or
        node.get("id") in ["start", "end"]) and
        node.get("type") != "bridge-node"
    )

def _is_loop_node(node: dict) -> bool:
    node_type = node.get("type", "")
    node_id = node.get("id", "")
    node_class = node.get("node_class", "")
    return node_type in ["loop-node", "loop"] or "loop" in node_id or "loop" in node_class

def _is_cycle_node(node: dict) -> bool:
    node_type = node.get("type", "")
    node_id = node.get("id", "")
    node_class = node.get("node_class", "")
    return node_type in ["cycle-node", "cycle"] or "cycle" in node_id or "cycle" in node_class

def _should_auto_advance_flow_node(node: dict) -> bool:
    if not _is_flow_node(node):
        return False
    if _is_loop_node(node) or _is_cycle_node(node):
        return True
    return len(_normalize_next_list(node)) <= 1

def get_automatic_transition(node: dict, var_prompt: list, loop_state: dict) -> str:
    node_id = node.get("id", "")
    next_list = _normalize_next_list(node)

    is_loop = _is_loop_node(node)
    is_cycle = _is_cycle_node(node)

    if is_loop:
        if loop_state is None:
            loop_state = {"counters": {}, "active_loop_id": None}
        loop_state["active_loop_id"] = node_id
        if node_id not in loop_state["counters"]:
            loop_state["counters"][node_id] = 0
        return extract_target(next_list[0]) if next_list else None

    if is_cycle:
        if loop_state is None:
            loop_state = {"counters": {}, "active_loop_id": None}

        loop_id = (
            loop_state.get("active_loop_id")
            or node.get("loop_id")
            or node.get("target_loop")
            or node.get("loop")
        )
        if not loop_id:
            for next_item in next_list:
                target = extract_target(next_item)
                if target:
                    target_node = find_node_by_id(var_prompt, target)
                    if target_node and (target_node.get("type") in ["loop-node", "loop"] or "loop" in target_node.get("id", "")):
                        loop_id = target
                        break

        loop_node = find_node_by_id(var_prompt, loop_id)
        if not loop_node:
            return extract_target(next_list[0]) if next_list else None

        loop_count = int(loop_node.get("loop_count", 2))
        if loop_id not in loop_state["counters"]:
            loop_state["counters"][loop_id] = 0

        loop_state["counters"][loop_id] += 1

        if loop_state["counters"][loop_id] < loop_count:
            return extract_target(next_list[0]) if next_list else loop_id
        else:
            loop_state["counters"][loop_id] = 0
            loop_state["active_loop_id"] = None
            loop_next_list = _normalize_next_list(loop_node)
            if len(loop_next_list) >= 2:
                return extract_target(loop_next_list[1])
            return None

    return extract_target(next_list[0]) if next_list else None

def _build_transition_state(
    node: dict,
    user_input: str,
    setting: str,
    history: Optional[list] = None,
) -> str:
    parts = [f"Current node: {node.get('displayName') or node.get('id')}"]
    if node.get("goal"):
        parts.append(f"Current goal/question: {node.get('goal')}")
    elif node.get("trigger_intent"):
        parts.append(f"Current flow trigger: {node.get('trigger_intent')}")
    if node.get("follow_up"):
        parts.append(f"Follow-up point: {node.get('follow_up')}")
    if setting:
        parts.append(f"Setting: {setting}")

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
    return "\n\n".join(parts)

def _resolve_transition_choice(
    selected_option: Optional[str],
    option_to_target: Dict[str, str],
    did_not_answer_key: Optional[str] = None,
) -> Optional[str]:
    if not selected_option:
        return None
    cleaned = selected_option.strip().strip("'").strip('"')
    cleaned_lower = cleaned.lower()

    if did_not_answer_key and cleaned_lower == did_not_answer_key.lower():
        return did_not_answer_key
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

def evaluate_prompt_transition(
    node: dict,
    user_input: str,
    var_prompt: list,
    base_prompt: str,
    setting: str,
    history: Optional[list] = None,
    transition_info: Optional[Dict[str, Any]] = None,
) -> str:
    next_list = _normalize_next_list(node)

    if not next_list:
        PipelineLogger.flow(f"Transition Evaluator skipped (no outgoing connections) on node '{node.get('id')}'")
        return None

    if len(next_list) == 1:
        single_target = extract_target(next_list[0])
        PipelineLogger.flow(
            f"Transition Evaluator skipped (single branch) on node '{node.get('id')}' -> '{single_target}'"
        )
        return single_target

    choices = []
    criteria: Dict[str, str] = {}
    option_to_target: Dict[str, str] = {}

    for item in next_list:
        if isinstance(item, dict):
            target = item.get("target")
            reason = (item.get("reason") or "").strip()
        else:
            target = str(item) if item else None
            reason = ""
        if not target:
            continue

        target_node = find_node_by_id(var_prompt, target)
        base_name = (
            (target_node.get("displayName") or target_node.get("label") or target).strip()
            if target_node else str(target).strip()
        )
        option_name = base_name if base_name not in criteria else f"{base_name} ({target})"
        if not reason:
            node_goal = (target_node.get("goal") or "").strip() if target_node else ""
            reason = f"Transition to {option_name}: {node_goal}" if node_goal else f"Transition to {option_name}"

        criteria[option_name] = reason
        option_to_target[option_name] = target
        choices.append((option_name, target, reason))

    if not choices:
        return None
    if len(choices) == 1:
        return choices[0][1]

    is_flow_start = _is_flow_node(node) or (
        node.get("node_class") == "reactive" and not (node.get("goal") or "").strip()
    )
    need_answer = bool(node.get("need_answer")) and not is_flow_start
    did_not_answer_key = None
    if need_answer:
        did_not_answer_key = "did_not_answer" if "did_not_answer" not in criteria else "__did_not_answer__"
        criteria[did_not_answer_key] = (
            "The user did not answer the question, ignored the prompt, or has not yet chosen any of the options above."
        )

    api_key = os.environ.get("JEV_API_KEY")
    if api_key:
        state = _build_transition_state(node=node, user_input=user_input, setting=setting, history=history)
        if need_answer:
            instruction = (
                "Select which outgoing dialogue path best matches the user's message based on the current goal and the option conditions. "
                f"If the user did not answer the question or did not address any of the options, select '{did_not_answer_key}'."
            )
        else:
            instruction = (
                "Select which outgoing dialogue path best matches the user's message based on the current goal and the option conditions."
            )

        PipelineLogger.flow(
            f"Transition Evaluator invoking Jev for node '{node.get('id')}' | "
            f"options={list(criteria.keys())} | need_answer={need_answer}"
        )
        try:
            evaluations = evaluate_decision(
                instruction=instruction,
                choices=criteria,
                message=state,
                question_key="transition_choice",
            )
            selected_option = evaluations[0]["choice"] if evaluations else None
            resolved = _resolve_transition_choice(selected_option, option_to_target, did_not_answer_key)
            PipelineLogger.llm_status(
                f"Jev Transition raw evaluations for '{node.get('id')}': {evaluations} | "
                f"selected_option='{selected_option}' -> resolved='{resolved}'"
            )

            if did_not_answer_key and resolved == did_not_answer_key:
                if transition_info is not None:
                    transition_info["did_not_answer"] = True
                    transition_info["selected_choice"] = selected_option
                PipelineLogger.llm_status(
                    f"Jev Transition Evaluator selected '{selected_option}' -> stay on '{node.get('id')}' and re-ask"
                )
                return node.get("id")

            if resolved:
                if transition_info is not None:
                    transition_info["did_not_answer"] = False
                    transition_info["selected_choice"] = selected_option
                PipelineLogger.llm_status(
                    f"Jev Transition Evaluator selected '{selected_option}' -> '{resolved}' | Options: {list(criteria.keys())}"
                )
                return resolved

            raise DecisionServiceError(
                f"Jev returned unrecognized transition choice '{selected_option}'. Expected one of: {list(criteria.keys())}"
            )
        except Exception as e:
            PipelineLogger.error("Jev transition decision failed", e)
            raise

    PipelineLogger.llm_status(
        f"JEV_API_KEY not found in environment. Transition Evaluator falling back to LLM classifier for node '{node.get('id')}'."
    )
    prompt = (
        f"You are a routing state machine coordinator.\n"
        f"Setting: {setting}\n"
        f"Base character info: {base_prompt}\n"
        f"Current node goal: {node.get('goal') or node.get('trigger_intent') or node.get('displayName', '')}\n\n"
        f"The user said: \"{user_input}\"\n\n"
        f"Select the best option from the choices below based on their description:\n"
    )
    for idx, (opt_name, target, reason) in enumerate(choices):
        prompt += f"{idx + 1}. Option: '{target}' ({opt_name}) - Condition: {reason}\n"
    if did_not_answer_key:
        prompt += f"{len(choices) + 1}. Option: '{did_not_answer_key}' - Condition: {criteria[did_not_answer_key]}\n"

    valid_ids = [target for _, target, _ in choices]
    if did_not_answer_key:
        valid_ids.append(did_not_answer_key)

    prompt += (
        f"\nRespond with ONLY the option ID (one of {valid_ids}) and absolutely nothing else. "
        f"If none of them match, respond with '{did_not_answer_key or choices[0][1]}'."
    )

    try:
        response_generator = api_request([{"role": "system", "content": prompt}], stream=False)
        res_text = ""
        if hasattr(response_generator, "__iter__") and not isinstance(response_generator, str):
            for chunk in response_generator:
                res_text += chunk
        else:
            res_text = str(response_generator)

        cleaned_res = res_text.strip().replace("'", "").replace('"', "")
        if did_not_answer_key and (did_not_answer_key in cleaned_res or cleaned_res in did_not_answer_key):
            if transition_info is not None:
                transition_info["did_not_answer"] = True
                transition_info["selected_choice"] = did_not_answer_key
            PipelineLogger.llm_status(
                f"LLM Transition Fallback (Jev NOT used) selected '{did_not_answer_key}' -> stay on '{node.get('id')}'"
            )
            return node.get("id")

        matched = None
        for _, target, _ in choices:
            if target in cleaned_res or cleaned_res in target:
                matched = target
                break
        chosen = matched or choices[0][1]
        PipelineLogger.llm_status(
            f"LLM Transition Fallback (Jev NOT used) for '{node.get('id')}': raw='{cleaned_res}' -> '{chosen}'"
        )
        return chosen
    except LLMServiceError:
        raise
    except Exception as e:
        logger.error(f"Error classifying next node: {e}")
        raise LLMServiceError(f"Failed to classify next dialogue node: {e}") from e

def traverse_fsm(
    user_input: str,
    active_node_id: str,
    layout: dict,
    var_prompt: list,
    base_prompt: str = "",
    setting: str = "",
    loop_state: dict = None,
    history: Optional[list] = None,
    transition_info: Optional[Dict[str, Any]] = None,
) -> tuple:
    """
    Traverses the FSM using prompt-based structures rather than purely visual nodes.
    Automatically advances through flow control nodes (start, loop, end).
    """
    local_info = transition_info if transition_info is not None else {}
    active_node = find_node_by_id(var_prompt, active_node_id)

    if not active_node:
        active_node = next((node for node in var_prompt if node.get("type") == "start-node" or node.get("id") == "start"), None)
        if not active_node and var_prompt:
            active_node = var_prompt[0]

    if not active_node:
        return None, {}, []

    auto_advance = _should_auto_advance_flow_node(active_node)
    PipelineLogger.flow(
        f"traverse_fsm | start_node='{active_node.get('id')}' "
        f"(type='{active_node.get('type')}', node_class='{active_node.get('node_class')}', "
        f"branches={len(_normalize_next_list(active_node))}, auto_advance={auto_advance})"
    )

    # Determine transition from current active node (bridge-node generates dialogue, not auto-skipped)
    if auto_advance:
        next_node_id = get_automatic_transition(active_node, var_prompt, loop_state)
        PipelineLogger.flow(f"traverse_fsm | automatic transition '{active_node.get('id')}' -> '{next_node_id}'")
    else:
        next_node_id = evaluate_prompt_transition(
            active_node,
            user_input,
            var_prompt,
            base_prompt,
            setting,
            history=history,
            transition_info=local_info,
        )

    # Automatically advance through subsequent flow nodes unless staying on node to re-ask
    if not local_info.get("did_not_answer"):
        visited_nodes = set()
        while next_node_id and next_node_id not in visited_nodes:
            visited_nodes.add(next_node_id)
            next_node = find_node_by_id(var_prompt, next_node_id)
            if not next_node:
                break

            if _should_auto_advance_flow_node(next_node):
                prev_id = next_node.get("id")
                next_node_id = get_automatic_transition(next_node, var_prompt, loop_state)
                PipelineLogger.flow(f"traverse_fsm | auto-advanced through '{prev_id}' -> '{next_node_id}'")
            else:
                break

    # Resolve target active node configuration
    next_node_config = find_node_by_id(var_prompt, next_node_id)
    if not next_node_config:
        next_node_config = active_node
        next_node_id = active_node.get("id") if active_node else next_node_id

    possible_next_nodes = []
    if next_node_config:
        for item in _normalize_next_list(next_node_config):
            if isinstance(item, dict):
                target = item.get("target")
                if target:
                    possible_next_nodes.append(target)
            elif item:
                possible_next_nodes.append(str(item))

    PipelineLogger.flow(
        f"traverse_fsm | resolved_node='{next_node_id}' | possible_next={possible_next_nodes}"
    )
    return next_node_id, next_node_config, possible_next_nodes