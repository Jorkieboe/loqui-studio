import random
import time
from typing import Dict, Any, List, Optional
from scripts.core.chatsession import traverse_fsm, extract_target, find_node_by_id, _is_flow_node
from scripts.core.session_manager import ChatSession
from scripts.core.intent_dispatcher import evaluate_intent, build_intent_tools, evaluate_bridge_turn
from scripts.services.rag_service import retrieve_hybrid, extract_metadata_categories, rewrite_query, RAGServiceError
from scripts.services.llm_service import api_request
from scripts.utils.config import format_error_for_client
from scripts.utils.helpers import is_empty_pov, extract_chunk_id_and_text, iter_history_turns
from scripts.utils.logger import PipelineLogger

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
    system_prompt = f"{base_prompt}\n\n"

    if dos:
        system_prompt += "do's:\n"
        for item in dos:
            system_prompt += f"- {item}\n"
        system_prompt += "\n"

    if donts:
        system_prompt += "dont's:\n"
        for item in donts:
            system_prompt += f"- {item}\n"
        system_prompt += "\n"

    if context:
        system_prompt += "Context:\n"
        for k, v in context.items():
            if v:
                system_prompt += f"- {k.capitalize()}: {v}\n"
        system_prompt += "\n"

    if active_node_config:
        system_prompt += "CURRENT GOAL (STRICTLY LEADING):\n"
        system_prompt += "This goal is your primary objective. It takes precedence over general background facts and must always be addressed in your response.\n"
        goal = active_node_config.get("goal")
        tone = active_node_config.get("tone")
        example = active_node_config.get("example")
        follow_up = active_node_config.get("follow_up")

        if goal:
            system_prompt += f"- Goal: {goal}\n"
        if tone:
            system_prompt += f"- Tone of voice: {tone}\n"
        if example:
            system_prompt += f"- Style Example: \"{example}\"\n"
        if follow_up:
            system_prompt += f"- Next follow up point to check: {follow_up}\n"
        if active_optional_prompt:
            system_prompt += f"- Optional instruction: {active_optional_prompt}\n"
        system_prompt += "\n"

    if bridge_directive:
        system_prompt += f"BRIDGE DIRECTIVE:\n{bridge_directive}\n\n"

    if reask_directive:
        system_prompt += f"RE-ASK DIRECTIVE:\n{reask_directive}\n\n"

    return system_prompt

def _shelve_active_flow(session_instance: Any, reactive_nodes: list, target_intent: str, active_node_id: str) -> None:
    if session_instance.active_flow_id and session_instance.active_flow_id != "main" and session_instance.active_flow_id != target_intent:
        curr_node = find_node_by_id(reactive_nodes, session_instance.active_flow_id)
        curr_label = curr_node.get("flow_label", session_instance.active_flow_id) if curr_node else session_instance.active_flow_id
        session_instance.open_topics.append({
            "flow_id": session_instance.active_flow_id,
            "flow_label": curr_label,
            "paused_node_id": active_node_id
        })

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
            target_node = find_node_by_id(var_prompt, target) if target else None
            label = (target_node.get("displayName") or target_node.get("label") or target) if target_node else target
            if label:
                options.append(f"{label} ({reason})" if reason else str(label))
        if options:
            base += f" Available paths to offer/ask about: {', '.join(options)}."
    return base

def _resolve_reactive_flow_node(
    reactive_node: dict,
    user_input: str,
    layout: dict,
    var_prompt: list,
    base_prompt: str,
    setting: str,
    loop_state: dict,
    history: Optional[List[Dict[str, str]]] = None,
    transition_info: Optional[Dict[str, Any]] = None,
) -> tuple:
    if (reactive_node.get("goal") or "").strip():
        child_trans = reactive_node.get("next", [])
        possible_next = [extract_target(t) for t in child_trans if extract_target(t)] if isinstance(child_trans, list) else []
        return reactive_node.get("id"), reactive_node, possible_next

    next_trans = [t for t in (reactive_node.get("next") or []) if extract_target(t)]
    PipelineLogger.flow(
        f"Resolving reactive flow '{reactive_node.get('id')}' | "
        f"branches={len(next_trans)} | targets={[extract_target(t) for t in next_trans]}"
    )
    if not next_trans:
        return reactive_node.get("id"), reactive_node, []

    if len(next_trans) == 1:
        first_target = extract_target(next_trans[0])
        first_child = find_node_by_id(var_prompt, first_target)
        if not first_child or first_child.get("type") == "bridge-node":
            return reactive_node.get("id"), reactive_node, [first_target] if first_target else []
        if _is_flow_node(first_child):
            return traverse_fsm(
                user_input=user_input,
                active_node_id=first_child.get("id"),
                layout=layout,
                var_prompt=var_prompt,
                base_prompt=base_prompt,
                setting=setting,
                loop_state=loop_state,
                history=history,
                transition_info=transition_info,
            )
        child_trans = first_child.get("next", [])
        possible_next = [extract_target(t) for t in child_trans if extract_target(t)] if isinstance(child_trans, list) else []
        return first_child.get("id"), first_child, possible_next

    return traverse_fsm(
        user_input=user_input,
        active_node_id=reactive_node.get("id"),
        layout=layout,
        var_prompt=var_prompt,
        base_prompt=base_prompt,
        setting=setting,
        loop_state=loop_state,
        history=history,
        transition_info=transition_info,
    )

def _evaluate_node_optional_prompt(
    active_node_config: Optional[dict],
    history: List[Dict[str, str]],
    session_instance: Any,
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

    global_blocked_until = getattr(session_instance, "optional_global_blocked_until", None)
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
            last_any = getattr(session_instance, "optional_last_any_turn", None)
            if last_any is not None and (current_turn - int(last_any)) <= cooldown:
                info["reason"] = f"global_cooldown ({current_turn - int(last_any)}/{cooldown})"
                return info
            triggered = True
            info["reason"] = f"global_cooldown_ready ({cooldown})"
        else:
            last_by_node = getattr(session_instance, "optional_last_turn_by_node", None)
            if not isinstance(last_by_node, dict):
                last_by_node = {}
                session_instance.optional_last_turn_by_node = last_by_node
            last_local = last_by_node.get(node_id)
            if last_local is not None and (current_turn - int(last_local)) <= cooldown:
                info["reason"] = f"local_cooldown ({current_turn - int(last_local)}/{cooldown})"
                return info
            triggered = True
            info["reason"] = f"local_cooldown_ready ({cooldown})"

    if triggered:
        if not isinstance(getattr(session_instance, "optional_last_turn_by_node", None), dict):
            session_instance.optional_last_turn_by_node = {}
        if node_id:
            session_instance.optional_last_turn_by_node[node_id] = current_turn
        session_instance.optional_last_any_turn = current_turn
        if mode == "cooldown" and scope == "global" and cooldown > 0:
            session_instance.optional_global_blocked_until = current_turn + cooldown
        info["text"] = optional_text
        info["shown"] = True

    return info

def _configure_bridge_entry(
    bridge_node: dict,
    user_input: str,
    history: List[Dict[str, str]],
    rag_scheme_cfg: Any,
    cached_chunks: list,
    last_rag_mode: Optional[str],
    session_instance: Any,
) -> tuple[Optional[str], str]:
    session_instance.bridge_turns = 1
    max_turns = int(bridge_node.get("max_turns") if bridge_node.get("max_turns") is not None else 2)
    bridge_ext = bridge_node.get("ext_info") or "auto"
    need_chunk_decision = (bridge_ext == "auto" and bool(rag_scheme_cfg) and bool(cached_chunks))
    bridge_chunk_override = None
    if need_chunk_decision:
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

def _resolve_bridge_redirect(
    bridge_node: dict,
    user_input: str,
    layout: dict,
    var_prompt: list,
    base_prompt: str,
    setting: str,
    loop_state: dict,
    session_instance: Any,
    history: Optional[List[Dict[str, str]]] = None,
) -> tuple:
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
            return _resolve_reactive_flow_node(
                reactive_node=target_node,
                user_input=user_input,
                layout=layout,
                var_prompt=var_prompt,
                base_prompt=base_prompt,
                setting=setting,
                loop_state=loop_state,
                history=history,
            )

        session_instance.active_flow_id = "main"
        if target_node.get("node_class") == "flow" and target_node.get("type") not in ("end-node", "bridge-node"):
            return traverse_fsm(
                user_input=user_input,
                active_node_id=target_node.get("id"),
                layout=layout,
                var_prompt=var_prompt,
                base_prompt=base_prompt,
                setting=setting,
                loop_state=loop_state,
                history=history,
            )
        child_trans = target_node.get("next", [])
        possible_next = [extract_target(t) for t in child_trans if extract_target(t)] if isinstance(child_trans, list) else []
        return target_node.get("id"), target_node, possible_next

    if session_instance.open_topics:
        shelved = session_instance.open_topics.pop()
        flow_id = shelved.get("flow_id") or "main"
        session_instance.active_flow_id = flow_id
        flow_root = find_node_by_id(var_prompt, flow_id)
        resume_target = shelved.get("paused_node_id") or flow_id
        target_config = find_node_by_id(var_prompt, resume_target) or flow_root
        if target_config and (target_config.get("type") == "bridge-node" or not target_config.get("goal")):
            target_config = flow_root or target_config
        if target_config and target_config.get("node_class") == "reactive" and target_config.get("mode") != "standalone":
            return _resolve_reactive_flow_node(
                reactive_node=target_config,
                user_input=user_input,
                layout=layout,
                var_prompt=var_prompt,
                base_prompt=base_prompt,
                setting=setting,
                loop_state=loop_state,
                history=history,
            )
        if target_config:
            child_trans = target_config.get("next", [])
            possible_next = [extract_target(t) for t in child_trans if extract_target(t)] if isinstance(child_trans, list) else []
            return target_config.get("id"), target_config, possible_next

    session_instance.active_flow_id = "main"
    first_main = next((n for n in var_prompt if n.get("node_class") == "prompt" and n.get("type") != "bridge-node"), None)
    if first_main:
        child_trans = first_main.get("next", [])
        possible_next = [extract_target(t) for t in child_trans if extract_target(t)] if isinstance(child_trans, list) else []
        return first_main.get("id"), first_main, possible_next

    return bridge_node.get("id"), bridge_node, []

def run_dialogue_pipeline(
    user_input: str,
    active_node_id: str,
    history: List[Dict[str, str]],
    character_config: dict,
    loop_state: dict = None,
    session_instance: Any = None
) -> Dict[str, Any]:
    from scripts.services.ollama_service import manage_models, is_ollama_available, load_ollama_config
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

    if session_instance is None:
        session_instance = ChatSession(current_node_id=active_node_id, history=history)

    reactive_nodes = [n for n in var_prompt if n.get("node_class") == "reactive"]

    intent = "resume_current_flow"
    dynamic_tools = build_intent_tools(reactive_nodes, active_flow=session_instance.active_flow_id, open_topics=session_instance.open_topics) if reactive_nodes else []

    if reactive_nodes:
        _t0 = time.perf_counter()
        intent = evaluate_intent(
            user_input=user_input,
            history=history,
            reactive_nodes=reactive_nodes,
            active_flow=session_instance.active_flow_id,
            open_topics=session_instance.open_topics
        )
        PipelineLogger.timing("intent_evaluation", time.perf_counter() - _t0)

    available_tool_names = [t.get("function", {}).get("name") for t in dynamic_tools]
    PipelineLogger.flow(f"Intent resolved: '{intent}' | Available tools: {available_tool_names}")
    PipelineLogger.llm_status(f"Pipeline evaluated intent: '{intent}', current active_flow: '{session_instance.active_flow_id}'")

    bridge_directive = ""
    reask_directive = ""
    transition_info: Dict[str, Any] = {}
    bridge_chunk_override = None
    bridge_redirected = False
    starting_node = find_node_by_id(var_prompt, active_node_id)
    was_on_bridge = bool(starting_node and starting_node.get("type") == "bridge-node")
    rag_scheme_cfg = info.get("rag", {}).get("ragScheme")
    cached_chunks = getattr(session_instance, "last_retrieved_chunks", []) or []
    last_rag_mode = getattr(session_instance, "last_rag_mode", None)

    _t_fsm0 = time.perf_counter()
    if intent == "resume_current_flow":
        if was_on_bridge:
            bridge_node = starting_node
            max_turns = int(bridge_node.get("max_turns") if bridge_node.get("max_turns") is not None else 2)
            next_turn_num = (getattr(session_instance, "bridge_turns", 0) or 0) + 1
            after_max_turns = next_turn_num > max_turns
            bridge_ext = bridge_node.get("ext_info") or "auto"
            need_chunk_decision = (bridge_ext == "auto" and bool(rag_scheme_cfg) and bool(cached_chunks))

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
                    bridge_node=bridge_node,
                    user_input=user_input,
                    layout=layout,
                    var_prompt=var_prompt,
                    base_prompt=base_prompt,
                    setting=context.get("setting", ""),
                    loop_state=loop_state,
                    session_instance=session_instance,
                    history=history,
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
                    f"chunk_mode={bridge_chunk_override or bridge_ext})"
                )
        else:
            next_node_id, active_node_config, possible_next_nodes = traverse_fsm(
                user_input=user_input,
                active_node_id=active_node_id,
                layout=layout,
                var_prompt=var_prompt,
                base_prompt=base_prompt,
                setting=context.get("setting", ""),
                loop_state=loop_state,
                history=history,
                transition_info=transition_info,
            )
            if transition_info.get("did_not_answer"):
                reask_directive = _build_reask_directive(active_node_config, var_prompt)
                PipelineLogger.flow(
                    f"Node '{active_node_id}' stayed on current node (did_not_answer=True); re-asking user."
                )
            if active_node_config and active_node_config.get("type") == "bridge-node":
                bridge_chunk_override, bridge_directive = _configure_bridge_entry(
                    bridge_node=active_node_config,
                    user_input=user_input,
                    history=history,
                    rag_scheme_cfg=rag_scheme_cfg,
                    cached_chunks=cached_chunks,
                    last_rag_mode=last_rag_mode,
                    session_instance=session_instance,
                )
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
                start_node = next(
                    (n for n in var_prompt if n.get("type") == "start-node" or n.get("id") == "start"),
                    None
                )
                if start_node:
                    next_node_id = start_node.get("id")
                    start_trans = start_node.get("next", [])
                    possible_next_nodes = [
                        extract_target(t) for t in start_trans if extract_target(t)
                    ] if isinstance(start_trans, list) else []
                else:
                    first_main = next(
                        (n for n in var_prompt if n.get("node_class") == "prompt" and n.get("type") != "bridge-node"),
                        None
                    )
                    next_node_id = first_main.get("id") if first_main else "start"
                    main_trans = first_main.get("next", []) if first_main else []
                    possible_next_nodes = [
                        extract_target(t) for t in main_trans if extract_target(t)
                    ] if isinstance(main_trans, list) else []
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
                if target_config and (target_config.get("type") == "bridge-node" or not target_config.get("goal")):
                    target_config = matched_node
                if target_config and not target_config.get("goal"):
                    next_node_id, active_node_config, possible_next_nodes = _resolve_reactive_flow_node(
                        reactive_node=target_config,
                        user_input=user_input,
                        layout=layout,
                        var_prompt=var_prompt,
                        base_prompt=base_prompt,
                        setting=context.get("setting", ""),
                        loop_state=loop_state,
                        history=history,
                        transition_info=transition_info,
                    )
                else:
                    active_node_config = target_config
                    next_node_id = active_node_config.get("id")
                    child_trans = active_node_config.get("next", [])
                    possible_next_nodes = [extract_target(t) for t in child_trans if extract_target(t)] if isinstance(child_trans, list) else []
            else:
                PipelineLogger.flow(f"Flow activated from reactive node '{intent}': '{previous_flow}' -> '{intent}'")
                next_node_id, active_node_config, possible_next_nodes = _resolve_reactive_flow_node(
                    reactive_node=matched_node,
                    user_input=user_input,
                    layout=layout,
                    var_prompt=var_prompt,
                    base_prompt=base_prompt,
                    setting=context.get("setting", ""),
                    loop_state=loop_state,
                    history=history,
                    transition_info=transition_info,
                )

            if transition_info.get("did_not_answer"):
                reask_directive = _build_reask_directive(active_node_config, var_prompt)
                PipelineLogger.flow(
                    f"Reactive flow '{intent}' stayed on '{next_node_id}' (did_not_answer=True); re-asking user."
                )
            if active_node_config and active_node_config.get("type") == "bridge-node":
                bridge_chunk_override, bridge_directive = _configure_bridge_entry(
                    bridge_node=active_node_config,
                    user_input=user_input,
                    history=history,
                    rag_scheme_cfg=rag_scheme_cfg,
                    cached_chunks=cached_chunks,
                    last_rag_mode=last_rag_mode,
                    session_instance=session_instance,
                )
        else:
            session_instance.bridge_turns = 0
            next_node_id, active_node_config, possible_next_nodes = traverse_fsm(
                user_input=user_input,
                active_node_id=active_node_id,
                layout=layout,
                var_prompt=var_prompt,
                base_prompt=base_prompt,
                setting=context.get("setting", ""),
                loop_state=loop_state,
                history=history,
                transition_info=transition_info,
            )
            if transition_info.get("did_not_answer"):
                reask_directive = _build_reask_directive(active_node_config, var_prompt)
                PipelineLogger.flow(
                    f"Node '{active_node_id}' stayed on current node (did_not_answer=True); re-asking user."
                )

    PipelineLogger.timing("fsm_transition_resolution", time.perf_counter() - _t_fsm0)

    retrieved_chunks = []
    metadata_categories = {}
    rag_context_text = ""
    rag_errors: List[str] = []

    rag_settings = info.get("rag", {})
    rag_scheme = rag_settings.get("ragScheme")
    ext_info = active_node_config.get("ext_info", "disabled") if active_node_config else "disabled"
    executed_node_id = active_node_config.get("id") if active_node_config else active_node_id
    search_query = ""

    flow_filters = {}
    if session_instance.active_flow_id and session_instance.active_flow_id != "main":
        flow_node = find_node_by_id(var_prompt, session_instance.active_flow_id)
        if flow_node and isinstance(flow_node.get("rag_filters"), dict):
            flow_filters = flow_node.get("rag_filters") or {}
    else:
        start_node = next((n for n in var_prompt if n.get("type") == "start-node" or n.get("id") == "start"), None)
        if start_node and isinstance(start_node.get("rag_filters"), dict):
            flow_filters = start_node.get("rag_filters") or {}

    node_filters = active_node_config.get("rag_filters") or {} if active_node_config else {}
    metadata_filters = {}
    for k, v in flow_filters.items():
        if v:
            metadata_filters[k] = v
    if isinstance(node_filters, dict):
        for k, v in node_filters.items():
            if v:
                metadata_filters[k] = v

    is_bridge = active_node_config.get("type") == "bridge-node" if active_node_config else False
    if is_bridge:
        if not ext_info:
            ext_info = "auto"
        if ext_info == "auto":
            if bridge_chunk_override in ("reuse", "fetch"):
                ext_info = bridge_chunk_override
            elif getattr(session_instance, "last_retrieved_chunks", None):
                ext_info = "reuse"
            else:
                ext_info = "fetch"

    PipelineLogger.llm_status(f"Pipeline Active Node: {executed_node_id}, ext_info: {ext_info}, rag_scheme: {rag_scheme}")

    if ext_info in ["reuse", "resume", "resum"]:
        if not rag_scheme:
            msg = format_error_for_client(
                f"RAG retrieval requested on node '{executed_node_id}', but no RAG scheme is configured.",
                "Something went wrong with the knowledge base (RAG), so retrieval was skipped. Please contact the developer."
            )
            PipelineLogger.error("RAG scheme missing on reuse node; skipping retrieval")
            rag_errors.append(msg)
        else:
            retrieved_chunks = getattr(session_instance, "last_retrieved_chunks", []) or []
            if retrieved_chunks:
                PipelineLogger.rag(f"Reusing {len(retrieved_chunks)} cached RAG chunks for node '{executed_node_id}'")
            else:
                PipelineLogger.rag(f"No cached chunks to reuse for node '{executed_node_id}'. Fetching fresh chunks...")
                ext_info = "fetch"

    if ext_info == "fetch":
        if not rag_scheme:
            msg = format_error_for_client(
                f"RAG retrieval requested on node '{executed_node_id}', but no RAG scheme is configured.",
                "Something went wrong with the knowledge base (RAG), so retrieval was skipped. Please contact the developer."
            )
            PipelineLogger.error("RAG scheme missing on fetch node; skipping retrieval")
            rag_errors.append(msg)
        else:
            PipelineLogger.rag("Executing Retrieval-Augmented Generation (RAG)")
            try:
                node_goal = active_node_config.get("goal", "") if active_node_config else ""
                if is_bridge and not node_goal:
                    node_goal = active_node_config.get("displayName", "")
                _t_rw0 = time.perf_counter()
                search_query = rewrite_query(user_input, history, current_goal=node_goal)
                PipelineLogger.timing("rag_query_rewrite", time.perf_counter() - _t_rw0)

                pov = rag_settings.get("pov")
                if is_empty_pov(pov):
                    pov = "None"
                chunksize = rag_settings.get("chunksize", 4)
                seen_chunk_counts = getattr(session_instance, "seen_chunk_counts", None)
                if not isinstance(seen_chunk_counts, dict):
                    seen_chunk_counts = {}
                    session_instance.seen_chunk_counts = seen_chunk_counts

                _t_rag0 = time.perf_counter()
                retrieved_chunks = retrieve_hybrid(
                    search_query,
                    rag_scheme,
                    pov,
                    chunksize,
                    metadata_filters=metadata_filters,
                    seen_chunk_counts=seen_chunk_counts,
                    raw_user_query=user_input,
                )
                PipelineLogger.timing("rag_retrieval", time.perf_counter() - _t_rag0)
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
                rag_errors.append(
                    format_error_for_client(
                        f"RAG error: {rag_err}",
                        "Something went wrong with the knowledge base (RAG), so retrieval was skipped. Please contact the developer."
                    )
                )

    session_instance.last_rag_mode = ext_info

    if retrieved_chunks:
        rag_context_text = "Retrieved Chunks:\n"
        for chunk in retrieved_chunks:
            chunk_id, text_val = extract_chunk_id_and_text(chunk, default_id="N/A")
            rag_context_text += f"- [{chunk_id}]: {text_val}\n"
            PipelineLogger.rag(f"Retrieved chunk [{chunk_id}]: {text_val[:60]}...")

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
        if role in ["user", "assistant"]:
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

    _t_llm0 = time.perf_counter()
    response_stream = api_request(api_messages, stream=True)
    PipelineLogger.timing("main_llm_request_setup", time.perf_counter() - _t_llm0)

    active_step_id = active_node_config.get("id") if active_node_config else active_node_id
    active_step_name = (active_node_config.get("displayName") or active_node_config.get("label") or active_step_id) if active_node_config else active_step_id

    if next_node_id:
        session_instance.current_node_id = next_node_id

    return {
        "next_node_id": next_node_id,
        "active_step": active_step_id,
        "active_step_name": active_step_name,
        "possible_next_nodes": possible_next_nodes,
        "response_stream": response_stream,
        "retrieved_chunks": retrieved_chunks,
        "last_retrieved_chunks": getattr(session_instance, "last_retrieved_chunks", []),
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
        "bridge_turns": getattr(session_instance, "bridge_turns", 0),
        "bridge_redirected": bridge_redirected,
        "did_not_answer": bool(transition_info.get("did_not_answer", False)),
        "seen_chunk_counts": getattr(session_instance, "seen_chunk_counts", {}),
        "last_rag_mode": getattr(session_instance, "last_rag_mode", None),
        "optional_last_turn_by_node": getattr(session_instance, "optional_last_turn_by_node", {}),
        "optional_last_any_turn": getattr(session_instance, "optional_last_any_turn", None),
        "optional_global_blocked_until": getattr(session_instance, "optional_global_blocked_until", None),
        "optional_prompt": optional_prompt_info
    }