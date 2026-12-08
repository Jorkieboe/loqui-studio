import random
import time
from contextlib import contextmanager
from typing import Dict, Any, Generator, List, Optional
from scripts.core.chatsession import (
    traverse_fsm,
    extract_target,
    find_node_by_id,
    find_start_node,
    get_next_targets,
    node_label,
    _is_flow_node,
)
from scripts.core.session_manager import ChatSession
from scripts.core.intent_dispatcher import evaluate_intent, build_intent_tools, evaluate_bridge_turn
from scripts.services.ollama_service import manage_models, is_ollama_available, load_ollama_config
from scripts.services.rag_service import retrieve_hybrid, extract_metadata_categories, rewrite_query, RAGServiceError
from scripts.services.llm_service import api_request
from scripts.utils.config import format_error_for_client
from scripts.utils.helpers import is_empty_pov, extract_chunk_id_and_text, iter_history_turns
from scripts.utils.logger import PipelineLogger

RAG_CLIENT_ERROR = "Something went wrong with the knowledge base (RAG), so retrieval was skipped. Please contact the developer."
DEFAULT_BRIDGE_MAX_TURNS = 2

# ── Small node / timing helpers ──────────────────────────────────────────────

@contextmanager
def _timed(label: str) -> Generator[None, None, None]:
    start = time.perf_counter()
    try:
        yield
    finally:
        PipelineLogger.timing(label, time.perf_counter() - start)

def _node_result(node: dict) -> tuple:
    """(node_id, node_config, possible_next_ids) for landing directly on `node`."""
    return node.get("id"), node, get_next_targets(node)

def _is_bridge(node: Optional[dict]) -> bool:
    return bool(node) and node.get("type") == "bridge-node"

def _first_main_node(var_prompt: list) -> Optional[dict]:
    return next((n for n in var_prompt if n.get("node_class") == "prompt" and n.get("type") != "bridge-node"), None)

def _bridge_max_turns(bridge_node: dict) -> int:
    max_turns = bridge_node.get("max_turns")
    return int(max_turns if max_turns is not None else DEFAULT_BRIDGE_MAX_TURNS)

def _needs_chunk_decision(bridge_node: dict, rag_scheme: Any, cached_chunks: list) -> bool:
    return (bridge_node.get("ext_info") or "auto") == "auto" and bool(rag_scheme) and bool(cached_chunks)

def _missing_rag_scheme_error(node_id: str, mode: str) -> str:
    PipelineLogger.error(f"RAG scheme missing on {mode} node; skipping retrieval")
    return format_error_for_client(
        f"RAG retrieval requested on node '{node_id}', but no RAG scheme is configured.",
        RAG_CLIENT_ERROR,
    )

# ── Prompt assembly ──────────────────────────────────────────────────────────

def assemble_bridge_directive(open_topics: list, custom_goal: str = "", is_final_turn: bool = False) -> str:
    if custom_goal and custom_goal.strip():
        return custom_goal.strip()
    grounding_note = " Only suggest specific alternatives, categories, or venues that are present in the Reference Knowledge; otherwise ask an open preference question without inventing options."
    if is_final_turn:
        if open_topics:
            last_topic = open_topics[-1]
            label = last_topic.get("flow_label") or last_topic.get("flow_id", "previous topic")
            return f"Respond concisely using the Reference Knowledge, then gently ask if they would like to return to {label}.{grounding_note}"
        return f"Respond naturally using the Reference Knowledge and gently wrap up the current topic without forcing unrelated new questions.{grounding_note}"
    return f"Stay within the current topic and respond to the user's follow-up or preference using the Reference Knowledge. Do not force them to wrap up or switch topics yet.{grounding_note}"

def _bullet_section(header: str, items: list) -> str:
    return f"{header}\n" + "".join(f"- {item}\n" for item in items) + "\n"

def assemble_system_prompt(
    base_prompt: str,
    dos: list,
    donts: list,
    context: dict,
    active_node_config: dict,
    rag_context_text: str = "",
    bridge_directive: str = "",
    reask_directive: str = "",
    active_optional_prompt: str = ""
) -> str:
    sections = [f"{base_prompt}\n\n"]

    if dos:
        sections.append(_bullet_section("do's:", dos))
    if donts:
        sections.append(_bullet_section("dont's:", donts))
    if context:
        sections.append(_bullet_section("Context:", [f"{k.capitalize()}: {v}" for k, v in context.items() if v]))

    if active_node_config:
        example = active_node_config.get("example")
        goal_fields = [
            ("Goal", active_node_config.get("goal")),
            ("Tone of voice", active_node_config.get("tone")),
            ("Style Example", f"\"{example}\"" if example else None),
            ("Next follow up point to check", active_node_config.get("follow_up")),
            ("Optional instruction", active_optional_prompt),
        ]
        sections.append(_bullet_section(
            "CURRENT GOAL (STRICTLY LEADING):\n"
            "This goal is your primary objective. It takes precedence over general background facts and must always be addressed in your response.",
            [f"{label}: {value}" for label, value in goal_fields if value],
        ))

    if bridge_directive:
        sections.append(f"BRIDGE DIRECTIVE:\n{bridge_directive}\n\n")
    if reask_directive:
        sections.append(f"RE-ASK DIRECTIVE:\n{reask_directive}\n\n")

    return "".join(sections)

def _build_reask_directive(node_config: Optional[dict], var_prompt: list) -> str:
    base = (
        "The user did not answer your previous question or choose one of the options yet. "
        "Briefly acknowledge what they said if appropriate, stay in character, and re-ask your question clearly so the conversation can proceed."
    )
    if node_config and not (node_config.get("goal") or "").strip():
        options = []
        for item in node_config.get("next", []) or []:
            target = extract_target(item)
            reason = (item.get("reason") or "").strip() if isinstance(item, dict) else ""
            label = node_label(find_node_by_id(var_prompt, target), target) if target else target
            if label:
                options.append(f"{label} ({reason})" if reason else str(label))
        if options:
            base += f" Available paths to offer/ask about: {', '.join(options)}."
    return base

def _reask_if_unanswered(transition_info: dict, node_config: Optional[dict], var_prompt: list, log_msg: str) -> str:
    """Re-ask directive when the transition evaluator decided the user did not answer, else ''."""
    if not transition_info.get("did_not_answer"):
        return ""
    PipelineLogger.flow(log_msg)
    return _build_reask_directive(node_config, var_prompt)

# ── Flow navigation ──────────────────────────────────────────────────────────
# `nav` bundles the arguments every traversal needs:
# user_input, layout, var_prompt, base_prompt, setting, loop_state, history.

def _shelve_active_flow(session_instance: ChatSession, reactive_nodes: list, target_intent: str, active_node_id: str) -> None:
    if session_instance.active_flow_id and session_instance.active_flow_id != "main" and session_instance.active_flow_id != target_intent:
        curr_node = find_node_by_id(reactive_nodes, session_instance.active_flow_id)
        curr_label = curr_node.get("flow_label", session_instance.active_flow_id) if curr_node else session_instance.active_flow_id
        session_instance.open_topics.append({
            "flow_id": session_instance.active_flow_id,
            "flow_label": curr_label,
            "paused_node_id": active_node_id
        })

def _resolve_reactive_flow_node(
    reactive_node: dict,
    nav: Dict[str, Any],
    transition_info: Optional[Dict[str, Any]] = None,
) -> tuple:
    if (reactive_node.get("goal") or "").strip():
        return _node_result(reactive_node)

    targets = get_next_targets(reactive_node)
    PipelineLogger.flow(
        f"Resolving reactive flow '{reactive_node.get('id')}' | "
        f"branches={len(targets)} | targets={targets}"
    )

    if len(targets) == 1:
        first_child = find_node_by_id(nav["var_prompt"], targets[0])
        if not first_child or _is_bridge(first_child):
            return reactive_node.get("id"), reactive_node, targets
        if _is_flow_node(first_child):
            return traverse_fsm(active_node_id=first_child.get("id"), transition_info=transition_info, **nav)
        return _node_result(first_child)

    if not targets:
        return _node_result(reactive_node)

    return traverse_fsm(active_node_id=reactive_node.get("id"), transition_info=transition_info, **nav)

def _resolve_bridge_redirect(bridge_node: dict, nav: Dict[str, Any], session_instance: ChatSession) -> tuple:
    var_prompt = nav["var_prompt"]
    redirect_target = (bridge_node.get("redirect_target") or "").strip()

    if redirect_target:
        target_node = find_node_by_id(var_prompt, redirect_target)
        if not target_node:
            raise ValueError(f"Bridge '{bridge_node.get('id')}' redirect_target '{redirect_target}' not found.")
        if target_node.get("node_class") == "reactive":
            if target_node.get("mode") == "standalone":
                session_instance.active_flow_id = "main"
                return target_node.get("id"), target_node, []
            session_instance.active_flow_id = target_node.get("id")
            return _resolve_reactive_flow_node(target_node, nav)

        session_instance.active_flow_id = "main"
        if target_node.get("node_class") == "flow" and target_node.get("type") not in ("end-node", "bridge-node"):
            return traverse_fsm(active_node_id=target_node.get("id"), **nav)
        return _node_result(target_node)

    if session_instance.open_topics:
        shelved = session_instance.open_topics.pop()
        flow_id = shelved.get("flow_id") or "main"
        session_instance.active_flow_id = flow_id
        flow_root = find_node_by_id(var_prompt, flow_id)
        resume_target = shelved.get("paused_node_id") or flow_id
        target_config = find_node_by_id(var_prompt, resume_target) or flow_root
        if target_config and (_is_bridge(target_config) or not target_config.get("goal")):
            target_config = flow_root or target_config
        if target_config and target_config.get("node_class") == "reactive" and target_config.get("mode") != "standalone":
            return _resolve_reactive_flow_node(target_config, nav)
        if target_config:
            return _node_result(target_config)

    session_instance.active_flow_id = "main"
    first_main = _first_main_node(var_prompt)
    if first_main:
        return _node_result(first_main)

    return bridge_node.get("id"), bridge_node, []

def _configure_bridge_entry(
    bridge_node: dict,
    user_input: str,
    history: List[Dict[str, str]],
    rag_scheme: Any,
    cached_chunks: list,
    last_rag_mode: Optional[str],
    session_instance: ChatSession,
) -> tuple[Optional[str], str]:
    session_instance.bridge_turns = 1
    max_turns = _bridge_max_turns(bridge_node)
    bridge_chunk_override = None
    if _needs_chunk_decision(bridge_node, rag_scheme, cached_chunks):
        bridge_decision = evaluate_bridge_turn(
            user_input=user_input,
            history=history,
            bridge_node=bridge_node,
            last_rag_mode=last_rag_mode,
            bridge_turns=1,
            max_turns=max_turns,
            after_max_turns=False,
            need_action_decision=False,
            need_chunk_decision=True,
        )
        bridge_chunk_override = bridge_decision["chunk_mode"]
    bridge_directive = assemble_bridge_directive(
        session_instance.open_topics,
        custom_goal=bridge_node.get("goal") or "",
        is_final_turn=(1 >= max_turns),
    )
    PipelineLogger.flow(
        f"Entered bridge '{bridge_node.get('id')}' in flow '{session_instance.active_flow_id}' "
        f"(turn 1/{max_turns})"
    )
    return bridge_chunk_override, bridge_directive

# ── Optional prompt ──────────────────────────────────────────────────────────

def _evaluate_node_optional_prompt(
    active_node_config: Optional[dict],
    history: List[Dict[str, str]],
    session_instance: ChatSession,
) -> Dict[str, Any]:
    if not isinstance(active_node_config, dict):
        return {"text": "", "shown": False, "mode": None, "scope": None, "reason": "no_active_node"}

    optional_text = (active_node_config.get("optional_prompt") or "").strip()
    mode = (active_node_config.get("optional_prompt_mode") or "always").strip().lower()
    if mode not in ("always", "chance", "cooldown"):
        mode = "always"
    scope = (active_node_config.get("optional_prompt_cooldown_scope") or "local").strip().lower()
    if scope not in ("local", "global"):
        scope = "local"

    info: Dict[str, Any] = {
        "text": "",
        "configured_text": optional_text,
        "shown": False,
        "mode": mode,
        "scope": scope if mode == "cooldown" else None,
        "reason": "empty",
    }

    if not optional_text:
        return info

    node_id = active_node_config.get("id") or ""
    assistant_turn_count = sum(
        1 for role, text in iter_history_turns(history or [])
        if role in ("assistant", "character") and str(text).strip()
    )
    current_turn = assistant_turn_count + 1

    global_blocked_until = session_instance.optional_global_blocked_until
    if global_blocked_until is not None and current_turn <= int(global_blocked_until):
        info["reason"] = f"global_cooldown ({current_turn}/{global_blocked_until})"
        return info

    triggered = False
    cooldown = 0

    if mode == "always":
        triggered = True
        info["reason"] = "always"
    elif mode == "chance":
        try:
            chance_pct = float(active_node_config.get("optional_prompt_chance", 30))
        except (TypeError, ValueError):
            chance_pct = 30.0
        chance_pct = max(0.0, min(100.0, chance_pct))
        roll = random.random() * 100.0
        triggered = roll < chance_pct
        info["reason"] = f"chance_{'hit' if triggered else 'miss'} ({chance_pct:.0f}%)"
    elif mode == "cooldown":
        try:
            cooldown = int(active_node_config.get("optional_prompt_cooldown", 2))
        except (TypeError, ValueError):
            cooldown = 2
        cooldown = max(0, cooldown)

        if scope == "global":
            last_turn = session_instance.optional_last_any_turn
        else:
            last_turn = session_instance.optional_last_turn_by_node.get(node_id)
        if last_turn is not None and (current_turn - int(last_turn)) <= cooldown:
            info["reason"] = f"{scope}_cooldown ({current_turn - int(last_turn)}/{cooldown})"
            return info
        triggered = True
        info["reason"] = f"{scope}_cooldown_ready ({cooldown})"

    if triggered:
        if node_id:
            session_instance.optional_last_turn_by_node[node_id] = current_turn
        session_instance.optional_last_any_turn = current_turn
        if mode == "cooldown" and scope == "global" and cooldown > 0:
            session_instance.optional_global_blocked_until = current_turn + cooldown
        info["text"] = optional_text
        info["shown"] = True

    return info

# ── Pipeline ─────────────────────────────────────────────────────────────────

def run_dialogue_pipeline(
    user_input: str,
    active_node_id: str,
    history: List[Dict[str, str]],
    character_config: dict,
    loop_state: Optional[dict] = None,
    session_instance: Optional[ChatSession] = None
) -> Dict[str, Any]:
    ollama_cfg = load_ollama_config()
    if ollama_cfg.get("enabled", True) and is_ollama_available():
        manage_models()

    info = character_config.get("info", {})
    prompts = character_config.get("prompts", {})
    layout = character_config.get("layout", {})

    base_prompt = prompts.get("base_prompt", "")
    dos = prompts.get("do", [])
    donts = prompts.get("don't", [])
    context = prompts.get("context", {})
    var_prompt = prompts.get("var_prompt", [])

    rag_settings = info.get("rag", {})
    rag_scheme = rag_settings.get("ragScheme")

    if session_instance is None:
        session_instance = ChatSession(current_node_id=active_node_id, history=history)

    nav: Dict[str, Any] = {
        "user_input": user_input,
        "layout": layout,
        "var_prompt": var_prompt,
        "base_prompt": base_prompt,
        "setting": context.get("setting", ""),
        "loop_state": loop_state,
        "history": history,
    }

    reactive_nodes = [n for n in var_prompt if n.get("node_class") == "reactive"]

    intent = "resume_current_flow"
    dynamic_tools = build_intent_tools(reactive_nodes, active_flow=session_instance.active_flow_id, open_topics=session_instance.open_topics) if reactive_nodes else []

    if reactive_nodes:
        with _timed("intent_evaluation"):
            intent = evaluate_intent(
                user_input=user_input,
                history=history,
                reactive_nodes=reactive_nodes,
                active_flow=session_instance.active_flow_id,
                open_topics=session_instance.open_topics
            )

    available_tool_names = [t.get("function", {}).get("name") for t in dynamic_tools]
    PipelineLogger.flow(f"Intent resolved: '{intent}' | Available tools: {available_tool_names}")
    PipelineLogger.llm_status(f"Pipeline evaluated intent: '{intent}', current active_flow: '{session_instance.active_flow_id}'")

    bridge_directive = ""
    reask_directive = ""
    transition_info: Dict[str, Any] = {}
    bridge_chunk_override = None
    bridge_redirected = False
    starting_node = find_node_by_id(var_prompt, active_node_id)
    was_on_bridge = _is_bridge(starting_node)
    cached_chunks = session_instance.last_retrieved_chunks or []
    last_rag_mode = session_instance.last_rag_mode

    def enter_bridge(bridge_node: dict) -> tuple[Optional[str], str]:
        return _configure_bridge_entry(
            bridge_node=bridge_node,
            user_input=user_input,
            history=history,
            rag_scheme=rag_scheme,
            cached_chunks=cached_chunks,
            last_rag_mode=last_rag_mode,
            session_instance=session_instance,
        )

    with _timed("fsm_transition_resolution"):
        if intent == "resume_current_flow":
            if was_on_bridge:
                bridge_node = starting_node
                max_turns = _bridge_max_turns(bridge_node)
                next_turn_num = (session_instance.bridge_turns or 0) + 1
                after_max_turns = next_turn_num > max_turns
                need_chunk_decision = _needs_chunk_decision(bridge_node, rag_scheme, cached_chunks)

                bridge_decision = evaluate_bridge_turn(
                    user_input=user_input,
                    history=history,
                    bridge_node=bridge_node,
                    last_rag_mode=last_rag_mode,
                    bridge_turns=next_turn_num,
                    max_turns=max_turns,
                    after_max_turns=after_max_turns,
                    need_action_decision=True,
                    need_chunk_decision=need_chunk_decision,
                )

                if bridge_decision["bridge_action"] == "redirect":
                    bridge_redirected = True
                    session_instance.bridge_turns = 0
                    previous_flow = session_instance.active_flow_id
                    next_node_id, active_node_config, possible_next_nodes = _resolve_bridge_redirect(
                        bridge_node, nav, session_instance
                    )
                    PipelineLogger.flow(
                        f"Bridge '{bridge_node.get('id')}' redirected after turn {next_turn_num} "
                        f"(max_turns={max_turns}): flow '{previous_flow}' -> '{session_instance.active_flow_id}', node -> '{next_node_id}'"
                    )
                else:
                    active_node_config = bridge_node
                    next_node_id = bridge_node.get("id")
                    redirect_target = (bridge_node.get("redirect_target") or "").strip()
                    possible_next_nodes = [redirect_target] if redirect_target else []
                    session_instance.bridge_turns = next_turn_num
                    if need_chunk_decision:
                        bridge_chunk_override = bridge_decision["chunk_mode"]
                    bridge_directive = assemble_bridge_directive(
                        session_instance.open_topics,
                        custom_goal=bridge_node.get("goal") or "",
                        is_final_turn=(next_turn_num >= max_turns),
                    )
                    PipelineLogger.flow(
                        f"Staying on bridge '{next_node_id}' (turn {next_turn_num}/{max_turns}, "
                        f"chunk_mode={bridge_chunk_override or bridge_node.get('ext_info') or 'auto'})"
                    )
            else:
                next_node_id, active_node_config, possible_next_nodes = traverse_fsm(
                    active_node_id=active_node_id, transition_info=transition_info, **nav
                )
                reask_directive = _reask_if_unanswered(
                    transition_info, active_node_config, var_prompt,
                    f"Node '{active_node_id}' stayed on current node (did_not_answer=True); re-asking user.",
                )
                if _is_bridge(active_node_config):
                    bridge_chunk_override, bridge_directive = enter_bridge(active_node_config)
                else:
                    session_instance.bridge_turns = 0
        else:
            matched_node = find_node_by_id(reactive_nodes, intent)
            if matched_node and matched_node.get("mode") == "standalone":
                active_node_config = matched_node
                if was_on_bridge:
                    previous_flow = session_instance.active_flow_id
                    session_instance.bridge_turns = 0
                    session_instance.active_flow_id = "main"
                    bridge_redirected = True
                    main_entry = find_start_node(var_prompt) or _first_main_node(var_prompt)
                    next_node_id = main_entry.get("id") if main_entry else "start"
                    possible_next_nodes = get_next_targets(main_entry)
                    PipelineLogger.flow(
                        f"Standalone node '{intent}' triggered on bridge '{active_node_id}'; "
                        f"stopping flow '{previous_flow}' -> 'main' (next_node='{next_node_id}')"
                    )
                else:
                    next_node_id = active_node_id
                    possible_next_nodes = []
            elif matched_node:
                shelved_idx = next(
                    (i for i, t in enumerate(session_instance.open_topics) if t.get("flow_id") == intent),
                    None
                )
                if not was_on_bridge:
                    _shelve_active_flow(session_instance, reactive_nodes, intent, active_node_id)
                session_instance.bridge_turns = 0
                previous_flow = session_instance.active_flow_id
                session_instance.active_flow_id = intent
                if shelved_idx is not None:
                    shelved = session_instance.open_topics.pop(shelved_idx)
                    PipelineLogger.flow(f"Flow resumed from open topics: '{previous_flow}' -> '{intent}'")
                    resume_target = shelved.get("paused_node_id") or intent
                    target_config = find_node_by_id(var_prompt, resume_target) or matched_node
                    if _is_bridge(target_config) or not target_config.get("goal"):
                        target_config = matched_node
                    if not target_config.get("goal"):
                        next_node_id, active_node_config, possible_next_nodes = _resolve_reactive_flow_node(
                            target_config, nav, transition_info
                        )
                    else:
                        next_node_id, active_node_config, possible_next_nodes = _node_result(target_config)
                else:
                    PipelineLogger.flow(f"Flow activated from reactive node '{intent}': '{previous_flow}' -> '{intent}'")
                    next_node_id, active_node_config, possible_next_nodes = _resolve_reactive_flow_node(
                        matched_node, nav, transition_info
                    )

                reask_directive = _reask_if_unanswered(
                    transition_info, active_node_config, var_prompt,
                    f"Reactive flow '{intent}' stayed on '{next_node_id}' (did_not_answer=True); re-asking user.",
                )
                if _is_bridge(active_node_config):
                    bridge_chunk_override, bridge_directive = enter_bridge(active_node_config)
            else:
                session_instance.bridge_turns = 0
                next_node_id, active_node_config, possible_next_nodes = traverse_fsm(
                    active_node_id=active_node_id, transition_info=transition_info, **nav
                )
                reask_directive = _reask_if_unanswered(
                    transition_info, active_node_config, var_prompt,
                    f"Node '{active_node_id}' stayed on current node (did_not_answer=True); re-asking user.",
                )

    retrieved_chunks = []
    metadata_categories = {}
    rag_context_text = ""
    rag_errors: List[str] = []

    ext_info = active_node_config.get("ext_info", "disabled") if active_node_config else "disabled"
    executed_node_id = active_node_config.get("id") if active_node_config else active_node_id
    search_query = ""

    if session_instance.active_flow_id and session_instance.active_flow_id != "main":
        filter_source = find_node_by_id(var_prompt, session_instance.active_flow_id)
    else:
        filter_source = find_start_node(var_prompt)
    flow_filters = (filter_source or {}).get("rag_filters")
    node_filters = (active_node_config or {}).get("rag_filters")
    # Node filters override flow filters; empty values are dropped.
    metadata_filters = {
        k: v
        for source in (flow_filters, node_filters) if isinstance(source, dict)
        for k, v in source.items() if v
    }

    is_bridge = _is_bridge(active_node_config)
    if is_bridge:
        if not ext_info:
            ext_info = "auto"
        if ext_info == "auto":
            if bridge_chunk_override in ("reuse", "fetch"):
                ext_info = bridge_chunk_override
            elif session_instance.last_retrieved_chunks:
                ext_info = "reuse"
            else:
                ext_info = "fetch"

    PipelineLogger.llm_status(f"Pipeline Active Node: {executed_node_id}, ext_info: {ext_info}, rag_scheme: {rag_scheme}")

    if ext_info in ("reuse", "resume", "resum"):
        if not rag_scheme:
            rag_errors.append(_missing_rag_scheme_error(executed_node_id, "reuse"))
        else:
            retrieved_chunks = session_instance.last_retrieved_chunks or []
            if retrieved_chunks:
                PipelineLogger.rag(f"Reusing {len(retrieved_chunks)} cached RAG chunks for node '{executed_node_id}'")
            else:
                PipelineLogger.rag(f"No cached chunks to reuse for node '{executed_node_id}'. Fetching fresh chunks...")
                ext_info = "fetch"

    if ext_info == "fetch":
        if not rag_scheme:
            rag_errors.append(_missing_rag_scheme_error(executed_node_id, "fetch"))
        else:
            PipelineLogger.rag("Executing Retrieval-Augmented Generation (RAG)")
            try:
                node_goal = active_node_config.get("goal", "") if active_node_config else ""
                if is_bridge and not node_goal:
                    node_goal = active_node_config.get("displayName", "")
                with _timed("rag_query_rewrite"):
                    search_query = rewrite_query(user_input, history, current_goal=node_goal)

                pov = rag_settings.get("pov")
                if is_empty_pov(pov):
                    pov = "None"
                chunksize = rag_settings.get("chunksize", 4)
                seen_chunk_counts = session_instance.seen_chunk_counts

                with _timed("rag_retrieval"):
                    retrieved_chunks = retrieve_hybrid(
                        search_query,
                        rag_scheme,
                        pov,
                        chunksize,
                        metadata_filters=metadata_filters,
                        seen_chunk_counts=seen_chunk_counts,
                        raw_user_query=user_input,
                    )
                session_instance.last_retrieved_chunks = retrieved_chunks
                for chunk in retrieved_chunks:
                    cid, _ = extract_chunk_id_and_text(chunk)
                    if cid:
                        cid_str = str(cid)
                        seen_chunk_counts[cid_str] = int(seen_chunk_counts.get(cid_str, 0) or 0) + 1
            except RAGServiceError as rag_err:
                PipelineLogger.error("RAG retrieval failed; skipping retrieval", rag_err)
                retrieved_chunks = []
                session_instance.last_retrieved_chunks = []
                rag_errors.append(format_error_for_client(f"RAG error: {rag_err}", RAG_CLIENT_ERROR))

    session_instance.last_rag_mode = ext_info

    if retrieved_chunks:
        # Shuffle only the prompt-facing order; retrieval ranking (relevance) is preserved
        # everywhere else (session cache, seen_chunk_counts, metadata). This avoids the LLM
        # always favoring whichever chunk happens to rank first (e.g. always the same tip).
        shuffled_chunks = list(retrieved_chunks)
        random.shuffle(shuffled_chunks)

        chunk_lines = ["Retrieved Chunks:"]
        for chunk in shuffled_chunks:
            chunk_id, text_val = extract_chunk_id_and_text(chunk, default_id="N/A")
            chunk_lines.append(f"- [{chunk_id}]: {text_val}")
            PipelineLogger.rag(f"Retrieved chunk [{chunk_id}]: {text_val[:60]}...")
        rag_context_text = "\n".join(chunk_lines) + "\n"

        metadata_categories = extract_metadata_categories(retrieved_chunks)
        PipelineLogger.rag(f"Metadata categories: {metadata_categories}")

    optional_prompt_info = _evaluate_node_optional_prompt(
        active_node_config=active_node_config,
        history=history,
        session_instance=session_instance,
    )
    if optional_prompt_info["configured_text"]:
        state_label = "SHOWN" if optional_prompt_info["shown"] else "HIDDEN"
        PipelineLogger.flow(
            f"Optional prompt on '{executed_node_id}' {state_label} "
            f"(mode={optional_prompt_info['mode']}, scope={optional_prompt_info['scope']}, "
            f"reason={optional_prompt_info['reason']})"
        )

    system_prompt = assemble_system_prompt(
        base_prompt=base_prompt,
        dos=dos,
        donts=donts,
        context=context,
        active_node_config=active_node_config,
        bridge_directive=bridge_directive,
        reask_directive=reask_directive,
        active_optional_prompt=optional_prompt_info["text"]
    )

    PipelineLogger.llm_status(system_prompt)

    api_messages = [{"role": "system", "content": system_prompt}]
    for role, text in iter_history_turns(history):
        if role in ("user", "assistant"):
            api_messages.append({"role": role, "content": text})

    rag_section = ""
    if rag_context_text:
        rag_section = (
            "--- BACKGROUND REFERENCE KNOWLEDGE (SECONDARY) ---\n"
            f"{rag_context_text}\n"
            "CRITICAL INSTRUCTIONS FOR REFERENCE KNOWLEDGE:\n"
            "- Your CURRENT GOAL is strictly leading. Do NOT replace, skip, or derail your goal to recite these facts.\n"
            "- Use these reference facts ONLY as supporting background to enrich your answer while fulfilling your goal.\n"
            "- If any reference detail is not directly relevant to your current goal and character perspective, ignore it.\n"
            "- STRICT FACTUAL GROUNDING: For real-world or historical facts (specific places, venues, names, dates, or events), rely ONLY on the Reference Knowledge above, your character instructions, and the conversation history. Do NOT pull unprovided facts or extra details from your internal training memory.\n"
            "---------------------------------------------------\n\n"
        )
    elif rag_scheme:
        rag_section = (
            "--- BACKGROUND REFERENCE KNOWLEDGE ---\n"
            "(No reference chunks were retrieved or active for this turn.)\n"
            "STRICT FACTUAL GROUNDING:\n"
            "- Do NOT pull real-world facts, specific venues, names, dates, or historical details from your internal training memory.\n"
            "- Rely ONLY on your character instructions and the conversation history. If specific facts are requested that you do not have, stay in character and keep it general or admit you do not know.\n"
            "--------------------------------------\n\n"
        )

    flow_instruction = (
        "- Re-ask required: The user did not answer your previous question. You MUST clearly re-ask your question or prompt them to choose in this reply."
        if reask_directive
        else "- Natural conversation flow: Do NOT end every turn with a question. Only ask a question if your current goal strictly requires it. Statements, casual reactions, or friendly sign-offs are preferred."
    )

    user_payload = f"""{rag_section}Instructions:
    - Address the user's message while strictly executing your CURRENT GOAL.
    - Avoid repeating yourself, and do not repeat facts, phrases, or sentence structures you have already used.
    - Speak naturally from your character's persona and time period. If something is beyond your realistic knowledge, express natural ignorance or deflect in character.
    {flow_instruction}
    - Do NOT use robotic chatbot filler or customer-service praise (e.g. 'Zeker weten!', 'Goede keuze!', 'Ah, dat klinkt goed!', 'Lekker, toch?'). Respond authentically as a human.

    User message: {user_input}"""

    api_messages.append({"role": "user", "content": user_payload})

    with _timed("main_llm_request_setup"):
        response_stream = api_request(api_messages, stream=True)

    active_step_id = active_node_config.get("id") if active_node_config else active_node_id
    active_step_name = node_label(active_node_config, active_step_id)

    if next_node_id:
        session_instance.current_node_id = next_node_id

    return {
        "next_node_id": next_node_id,
        "active_step": active_step_id,
        "active_step_name": active_step_name,
        "possible_next_nodes": possible_next_nodes,
        "response_stream": response_stream,
        "retrieved_chunks": retrieved_chunks,
        "last_retrieved_chunks": session_instance.last_retrieved_chunks,
        "metadata_categories": metadata_categories,
        "active_flow_id": session_instance.active_flow_id,
        "open_topics": session_instance.open_topics,
        "intent": intent,
        "dynamic_tools": dynamic_tools,
        "rag_scheme": rag_scheme,
        "rag_ext_info": ext_info,
        "rag_filters": metadata_filters,
        "rag_search_query": search_query,
        "rag_errors": rag_errors,
        "system_prompt": system_prompt,
        "user_payload": user_payload,
        "bridge_turns": session_instance.bridge_turns,
        "bridge_redirected": bridge_redirected,
        "did_not_answer": bool(transition_info.get("did_not_answer", False)),
        "seen_chunk_counts": session_instance.seen_chunk_counts,
        "last_rag_mode": session_instance.last_rag_mode,
        "optional_last_turn_by_node": session_instance.optional_last_turn_by_node,
        "optional_last_any_turn": session_instance.optional_last_any_turn,
        "optional_global_blocked_until": session_instance.optional_global_blocked_until,
        "optional_prompt": optional_prompt_info
    }
